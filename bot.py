from __future__ import annotations

import asyncio
import concurrent.futures
import dataclasses
import functools
import math
import random
import shutil
import time
from collections import deque
from pathlib import Path
from typing import Awaitable, Callable, Coroutine, TypeVar

import discord
from discord import app_commands
from discord.ext import commands
from music_audio_buffer import BufferedOpusAudio
from music_autoplay_logging import describe_autoplay_track, log_autoplay_event
from music_autoplay_policy import (
    autoplay_can_refill,
    clear_autoplay_candidate_pool,
    consume_autoplay_candidate,
    get_autoplay_recent_overlap_counts,
    get_autoplay_recent_penalty,
    get_autoplay_refill_candidate_count,
    get_recent_playbacks,
    get_autoplay_retry_delay,
    get_autoplay_seed,
    log_autoplay_selection,
    remember_autoplay_track,
    remember_recent_playback,
    replace_autoplay_candidate_pool,
    select_autoplay_candidates,
)
from music_models import (
    AUTOPLAY_CANDIDATE_POOL_CAP,
    MAX_PLAYBACK_ATTEMPTS,
    GuildMusicState,
    Track,
    remove_queued_track_by_id,
    remove_queued_track_range_by_ids,
    remove_queued_tracks_before_id,
    requeue_track_after_playback_error,
    reset_track_playback_attempts,
    reset_track_playback_state,
)
from music_discord_display import (
    CONTROL_PANEL_TITLES,
    LYRICS_INLINE_LIMIT,
    RECENT_PLAYBACK_DELETE_SECONDS,
    delete_interaction_response_later,
    delete_message_later,
    delete_music_request_message,
    describe_queue_selection,
    is_silent_music_channel,
    log_discord_http_error,
    make_bulk_embed,
    make_idle_player_embed,
    make_lyrics_embed,
    make_lyrics_file,
    make_player_embed,
    make_queue_embed,
    make_recent_playback_embed,
    make_track_embed,
    notify_playback_error,
    send_music_request_reply,
    truncate_option_text,
)
from music_extraction import (
    begin_extraction_shutdown,
    clamp_auto_count,
    extract_auto_tracks,
    extract_auto_tracks_from_seed,
    extract_track,
    extract_tracks,
    resolve_track_stream,
    shutdown_auxiliary_operations,
    shutdown_auxiliary_workers,
)
from music_lyrics_sources import (
    LYRICS_LOOKUP_TIMEOUT_SECONDS,
    LyricsLookupError,
    get_native_metadata_language,
    lookup_native_song,
    lookup_track_lyrics,
)
from music_request_parsing import is_bulk_youtube_url
from music_track_metadata import get_track_identity_keys
from music_config import (
    AUDIO_READ_AHEAD,
    AUTOPLAY_BUTTON_CUSTOM_ID,
    AUTOPLAY_REFILL_CANDIDATES,
    AUTOPLAY_START_DELAY_SECONDS,
    CONTROL_PANEL_HISTORY_LIMIT,
    DEFAULT_AUTO_TRACKS,
    DEV_GUILD_ID,
    DISCORD_TOKEN,
    EMPTY_CHANNEL_DISCONNECT_DELAY_SECONDS,
    EPHEMERAL_RESPONSE_DELETE_SECONDS,
    FFMPEG_EXECUTABLE,
    FFMPEG_OPTIONS,
    IDLE_VOICE_DISCONNECT_DELAY_SECONDS,
    LYRICS_START_DELAY_SECONDS,
    MAX_AUTO_TRACKS,
    MUSIC_CHANNEL_NAME,
    MUSIC_FEEDBACK_DELETE_SECONDS,
    NATIVE_METADATA_LYRICS,
    NEXT_STREAM_PREFETCH_LEAD_SECONDS,
    QUEUE_DELETE_RESPONSE_DELETE_SECONDS,
    QUEUE_SELECT_LIMIT,
    VOICE_DISCONNECT_TIMEOUT_SECONDS,
    VOICE_DROP_RECONNECT_GRACE_SECONDS,
    VOICE_RECONNECT_GRACE_SECONDS,
    clear_control_message_id,
    configured_autoplay_enabled,
    get_control_message_id,
    get_music_channel_id,
    load_music_channel_config,
    logger,
    set_autoplay_enabled,
    set_control_message_id,
    set_music_channel,
)
from music_egress import ProxiedFFmpegOpusAudio
from music_voice_diagnostics import VoiceHealthMonitor
from music_ytdl import (
    YouTubeCircuitOpenError,
    YtdlJobKind,
    wait_for_task_completion_despite_cancellation,
    youtube_egress,
    ytdl_scheduler,
)

T = TypeVar("T")
AUTOPLAY_SEED_CHANGE_POLL_SECONDS = 5.0
RECENT_PLAYBACK_BUTTON_CUSTOM_ID = "music:recent_playback"

lyrics_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=1,
    thread_name_prefix="music-lyrics",
)
lyrics_executor_closing = False
lyrics_executor_shutdown_task: asyncio.Task[None] | None = None
bot_shutdown_started = False
voice_operation_tasks: set[asyncio.Task] = set()
housekeeping_tasks: set[asyncio.Task] = set()


def begin_lyrics_executor_shutdown() -> None:
    global lyrics_executor_closing
    lyrics_executor_closing = True


def begin_bot_shutdown() -> None:
    global bot_shutdown_started
    bot_shutdown_started = True
    begin_extraction_shutdown()
    begin_lyrics_executor_shutdown()


async def shutdown_lyrics_executor() -> None:
    global lyrics_executor_shutdown_task
    begin_lyrics_executor_shutdown()
    if lyrics_executor_shutdown_task is None:
        lyrics_executor_shutdown_task = asyncio.create_task(
            asyncio.to_thread(
                lyrics_executor.shutdown,
                wait=True,
                cancel_futures=True,
            )
        )
    cancellation_received, shutdown_error = (
        await wait_for_task_completion_despite_cancellation(
            lyrics_executor_shutdown_task
        )
    )
    if shutdown_error is not None:
        raise shutdown_error
    if cancellation_received:
        raise asyncio.CancelledError


def finish_housekeeping_task(task: asyncio.Task) -> None:
    housekeeping_tasks.discard(task)
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.warning(
            "Housekeeping task failed: %s",
            error,
            exc_info=(type(error), error, error.__traceback__),
        )


def create_housekeeping_task(
    coroutine: Coroutine[object, object, T],
) -> asyncio.Task[T] | None:
    if bot_shutdown_started:
        coroutine.close()
        return None
    task = asyncio.create_task(coroutine)
    housekeeping_tasks.add(task)
    task.add_done_callback(finish_housekeeping_task)
    return task


async def shutdown_housekeeping_tasks() -> None:
    cancellation_received = False
    current_task = asyncio.current_task()
    if current_task is not None:
        housekeeping_tasks.discard(current_task)

    while housekeeping_tasks:
        tasks = list(housekeeping_tasks)
        for task in tasks:
            if not task.done() and task.cancelling() == 0:
                task.cancel()
            task_cancelled, _ = (
                await wait_for_task_completion_despite_cancellation(task)
            )
            cancellation_received = cancellation_received or task_cancelled
            housekeeping_tasks.discard(task)

    if cancellation_received:
        raise asyncio.CancelledError


def ffmpeg_is_available() -> bool:
    if Path(FFMPEG_EXECUTABLE).exists():
        return True
    return shutil.which(FFMPEG_EXECUTABLE) is not None


intents = discord.Intents.default()
intents.voice_states = True
intents.message_content = True


def track_voice_operation() -> asyncio.Task:
    if bot_shutdown_started:
        raise asyncio.CancelledError
    task = asyncio.current_task()
    if task is None:
        raise RuntimeError("Voice operation requires an asyncio task.")
    voice_operation_tasks.add(task)
    return task


async def shutdown_voice_operations() -> None:
    cancellation_received = False
    current_task = asyncio.current_task()
    if current_task is not None:
        voice_operation_tasks.discard(current_task)

    while voice_operation_tasks:
        tasks = list(voice_operation_tasks)
        for task in tasks:
            if task.done():
                voice_operation_tasks.discard(task)
                continue
            if task.cancelling() == 0:
                task.cancel()
            task_cancelled, _ = (
                await wait_for_task_completion_despite_cancellation(task)
            )
            cancellation_received = cancellation_received or task_cancelled
            voice_operation_tasks.discard(task)

    if cancellation_received:
        raise asyncio.CancelledError


async def cancel_music_background_tasks_for_shutdown() -> None:
    cancellation_received = False
    for state in list(music_states.values()):
        state.playback_generation += 1
        state.stop_requested = True
        clear_autoplay_candidate_pool(state)
        clear_pending_playback_advance(state)
        voice = state.voice
        if voice and (voice.is_playing() or voice.is_paused()):
            try:
                voice.stop()
            except Exception:
                logger.warning(
                    "Failed to stop voice playback during shutdown",
                    exc_info=True,
                )

    while True:
        tracked_tasks: list[tuple[GuildMusicState, str, asyncio.Task]] = []
        queue_tasks: list[tuple[GuildMusicState, int, asyncio.Task]] = []
        seen_tasks: set[asyncio.Task] = set()
        for state in list(music_states.values()):
            for attribute in (
                "advance_task",
                "noncritical_task",
                "stream_prefetch_task",
                "autoplay_task",
                "lyrics_task",
                "empty_channel_task",
                "idle_voice_task",
            ):
                task = getattr(state, attribute)
                if task is None:
                    continue
                if task.done():
                    if getattr(state, attribute) is task:
                        setattr(state, attribute, None)
                    continue
                if task in seen_tasks:
                    continue
                seen_tasks.add(task)
                tracked_tasks.append((state, attribute, task))
                if task.cancelling() == 0:
                    task.cancel()

            for message_id, task in list(state.queue_cleanup_tasks.items()):
                if task.done():
                    if state.queue_cleanup_tasks.get(message_id) is task:
                        state.queue_cleanup_tasks.pop(message_id, None)
                    continue
                if task in seen_tasks:
                    continue
                seen_tasks.add(task)
                queue_tasks.append((state, message_id, task))
                if task.cancelling() == 0:
                    task.cancel()

        if not tracked_tasks and not queue_tasks:
            break

        for state, attribute, task in tracked_tasks:
            task_cancelled, _ = (
                await wait_for_task_completion_despite_cancellation(task)
            )
            cancellation_received = cancellation_received or task_cancelled
            if getattr(state, attribute) is task:
                setattr(state, attribute, None)

        for state, message_id, task in queue_tasks:
            task_cancelled, _ = (
                await wait_for_task_completion_despite_cancellation(task)
            )
            cancellation_received = cancellation_received or task_cancelled
            if state.queue_cleanup_tasks.get(message_id) is task:
                state.queue_cleanup_tasks.pop(message_id, None)

    if cancellation_received:
        raise asyncio.CancelledError


class MusicBot(commands.Bot):
    _discord_close_task: asyncio.Task[None] | None = None

    async def _shutdown_discord_client(self) -> None:
        if self._discord_close_task is None:
            self._discord_close_task = asyncio.create_task(super().close())
        cancellation_received, close_error = (
            await wait_for_task_completion_despite_cancellation(
                self._discord_close_task
            )
        )
        if close_error is not None:
            raise close_error
        if cancellation_received:
            raise asyncio.CancelledError

    async def close(self) -> None:
        begin_bot_shutdown()
        try:
            try:
                try:
                    try:
                        await voice_health_monitor.stop()
                        await cancel_music_background_tasks_for_shutdown()
                    finally:
                        await shutdown_voice_operations()
                finally:
                    await shutdown_auxiliary_operations()
            finally:
                try:
                    await ytdl_scheduler.shutdown()
                finally:
                    youtube_egress.stop_all()
        finally:
            try:
                await shutdown_auxiliary_workers()
            finally:
                try:
                    await shutdown_lyrics_executor()
                finally:
                    try:
                        await shutdown_housekeeping_tasks()
                    finally:
                        await self._shutdown_discord_client()


bot = MusicBot(command_prefix="!", intents=intents)
music_states: dict[int, GuildMusicState] = {}
voice_health_monitor = VoiceHealthMonitor(
    lambda: [
        (guild_id, state.voice)
        for guild_id, state in music_states.items()
        if state.voice is not None
    ]
)
startup_initialization_lock = asyncio.Lock()
startup_initialized = False
commands_synced = False


def get_state(guild_id: int) -> GuildMusicState:
    if guild_id not in music_states:
        music_states[guild_id] = GuildMusicState(
            autoplay_enabled=configured_autoplay_enabled.get(guild_id, False)
        )
    return music_states[guild_id]


async def send_ephemeral_response(
    interaction: discord.Interaction,
    content: str | None = None,
    *,
    embed: discord.Embed | None = None,
    view: discord.ui.View | None = None,
    delete_after: float | None = EPHEMERAL_RESPONSE_DELETE_SECONDS,
) -> None:
    options: dict[str, object] = {"ephemeral": True}
    if embed is not None:
        options["embed"] = embed
    if view is not None:
        options["view"] = view
    await interaction.response.send_message(content, **options)
    if delete_after is not None:
        create_housekeeping_task(
            delete_interaction_response_later(interaction, delete_after)
        )


async def send_ephemeral_followup(
    interaction: discord.Interaction,
    content: str | None = None,
    *,
    embed: discord.Embed | None = None,
    file: discord.File | None = None,
    view: discord.ui.View | None = None,
    delete_after: float | None = EPHEMERAL_RESPONSE_DELETE_SECONDS,
) -> discord.WebhookMessage | None:
    options: dict[str, object] = {
        "ephemeral": True,
        "wait": True,
    }
    if embed is not None:
        options["embed"] = embed
    if file is not None:
        options["file"] = file
    if view is not None:
        options["view"] = view
    message = await interaction.followup.send(content, **options)
    if message is not None and delete_after is not None:
        create_housekeeping_task(delete_message_later(message, delete_after))
    return message


async def delete_queue_message_after(
    state: GuildMusicState,
    message_id: int,
    message: discord.InteractionMessage,
    delay_seconds: float,
) -> None:
    current_task = asyncio.current_task()
    try:
        await asyncio.sleep(delay_seconds)
        try:
            await message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as error:
            log_discord_http_error("deleting a private queue message", error)
    finally:
        if state.queue_cleanup_tasks.get(message_id) is current_task:
            state.queue_cleanup_tasks.pop(message_id, None)


def schedule_queue_message_cleanup(
    state: GuildMusicState,
    message: discord.InteractionMessage | None,
    delay_seconds: float,
) -> asyncio.Task[None] | None:
    if bot_shutdown_started or message is None:
        return None
    message_id = getattr(message, "id", None)
    if not isinstance(message_id, int):
        return None

    previous_task = state.queue_cleanup_tasks.pop(message_id, None)
    if previous_task is not None and not previous_task.done():
        previous_task.cancel()

    task = asyncio.create_task(
        delete_queue_message_after(
            state,
            message_id,
            message,
            delay_seconds,
        )
    )
    state.queue_cleanup_tasks[message_id] = task
    return task


def cancel_queue_message_cleanups(state: GuildMusicState) -> None:
    for task in state.queue_cleanup_tasks.values():
        if not task.done():
            task.cancel()
    state.queue_cleanup_tasks.clear()


async def send_queue_management_response(
    interaction: discord.Interaction,
    guild_id: int,
    *,
    content: str | None = None,
    embed: discord.Embed | None = None,
    view: discord.ui.View | None = None,
) -> None:
    options: dict[str, object] = {"ephemeral": True}
    if embed is not None:
        options["embed"] = embed
    if view is not None:
        options["view"] = view
    await interaction.response.send_message(content, **options)
    try:
        message = await interaction.original_response()
    except discord.HTTPException as error:
        log_discord_http_error("fetching a private queue message", error)
        return
    schedule_queue_message_cleanup(
        get_state(guild_id),
        message,
        EPHEMERAL_RESPONSE_DELETE_SECONDS,
    )


class QueueRemoveSelect(discord.ui.Select):
    def __init__(
        self,
        guild_id: int,
        *,
        interaction_lock: asyncio.Lock | None = None,
    ):
        self.guild_id = guild_id
        self.interaction_lock = interaction_lock or asyncio.Lock()
        state = get_state(guild_id)
        options = [
            discord.SelectOption(
                label=truncate_option_text(f"{index}. {track.title}"),
                description=truncate_option_text(f"신청자: {track.requester}", 100),
                value=track.track_id,
            )
            for index, track in enumerate(
                list(state.queue)[:QUEUE_SELECT_LIMIT],
                start=1,
            )
        ]
        super().__init__(
            placeholder="삭제할 대기열 곡을 선택하세요",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        state = get_state(self.guild_id)
        accepted_voice = state.voice
        selected_track_id = self.values[0]
        await interaction.response.defer()
        refresh_panel = False
        authorization_error: str | None = None
        try:
            async with self.interaction_lock:
                if state.voice is not accepted_voice:
                    authorization_error = (
                        "재생 상태가 변경되어 조작이 취소됐어요. 다시 시도해 주세요."
                    )
                else:
                    member_channel = getattr(
                        getattr(interaction.user, "voice", None),
                        "channel",
                        None,
                    )
                    if (
                        accepted_voice is None
                        or not accepted_voice.is_connected()
                        or member_channel != accepted_voice.channel
                    ):
                        authorization_error = (
                            "봇과 같은 음성 채널에 들어와야 조작할 수 있어요."
                        )

                if authorization_error is None:
                    removed = remove_queued_track_by_id(state, selected_track_id)
                else:
                    removed = None

                if authorization_error is None and removed is None:
                    replacement_view = (
                        QueueManageView(
                            self.guild_id,
                            interaction_lock=self.interaction_lock,
                        )
                        if state.queue
                        else None
                    )
                    await interaction.edit_original_response(
                        content="이미 삭제되었거나 찾을 수 없는 곡이에요.",
                        embed=make_queue_embed(state),
                        view=replacement_view,
                    )
                    if replacement_view is not None:
                        schedule_queue_message_cleanup(
                            state,
                            interaction.message,
                            EPHEMERAL_RESPONSE_DELETE_SECONDS,
                        )
                    return

                if removed is not None:
                    schedule_autoplay_refill(self.guild_id)
                    refresh_panel = state.current is not None
                    replacement_view = (
                        QueueManageView(
                            self.guild_id,
                            interaction_lock=self.interaction_lock,
                        )
                        if state.queue
                        else None
                    )
                    await interaction.edit_original_response(
                        content=f"대기열에서 `{removed.title}`을 삭제했어요.",
                        embed=make_queue_embed(state),
                        view=replacement_view,
                    )
                    schedule_queue_message_cleanup(
                        state,
                        interaction.message,
                        QUEUE_DELETE_RESPONSE_DELETE_SECONDS,
                    )
        finally:
            if refresh_panel:
                await update_control_panel(self.guild_id, state)

        if authorization_error is not None:
            await send_ephemeral_followup(interaction, authorization_error)


class QueueManageView(discord.ui.View):
    def __init__(
        self,
        guild_id: int,
        *,
        interaction_lock: asyncio.Lock | None = None,
    ):
        super().__init__(timeout=180)
        self.guild_id = guild_id
        self.interaction_lock = interaction_lock or asyncio.Lock()
        if get_state(guild_id).queue:
            self.add_item(
                QueueRemoveSelect(
                    guild_id,
                    interaction_lock=self.interaction_lock,
                )
            )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await ensure_same_voice_channel(interaction, get_state(self.guild_id))


class QueueRangeBoundarySelect(discord.ui.Select):
    def __init__(
        self,
        range_view: QueueRangeDeleteView,
        boundary: str,
        *,
        row: int,
    ):
        self.range_view = range_view
        self.boundary = boundary
        state = get_state(range_view.guild_id)
        options = [
            discord.SelectOption(
                label=truncate_option_text(f"{index}. {track.title}"),
                description=truncate_option_text(f"신청자: {track.requester}", 100),
                value=track.track_id,
            )
            for index, track in enumerate(
                list(state.queue)[:QUEUE_SELECT_LIMIT],
                start=1,
            )
        ]
        boundary_label = "시작" if boundary == "start" else "끝"
        super().__init__(
            placeholder=f"삭제 구간의 {boundary_label} 곡을 선택하세요",
            min_values=1,
            max_values=1,
            options=options,
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        selected_track_id = self.values[0]
        if self.boundary == "start":
            self.range_view.start_track_id = selected_track_id
        else:
            self.range_view.end_track_id = selected_track_id

        for option in self.options:
            option.default = option.value == selected_track_id
        self.range_view.confirm_button.disabled = not (
            self.range_view.start_track_id and self.range_view.end_track_id
        )
        await interaction.response.defer()
        async with self.range_view.interaction_lock:
            if self.range_view.is_finished():
                return

            state = get_state(self.range_view.guild_id)
            await interaction.edit_original_response(
                content=self.range_view.make_selection_content(state),
                embed=make_queue_embed(state),
                view=self.range_view,
            )
            schedule_queue_message_cleanup(
                state,
                interaction.message,
                EPHEMERAL_RESPONSE_DELETE_SECONDS,
            )


class QueueRangeDeleteButton(discord.ui.Button):
    def __init__(self, range_view: QueueRangeDeleteView):
        self.range_view = range_view
        super().__init__(
            label="선택 구간 삭제",
            emoji="✂️",
            style=discord.ButtonStyle.danger,
            disabled=True,
            row=2,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.range_view.delete_selected_range(interaction)


class QueueRangeDeleteView(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=180)
        self.guild_id = guild_id
        self.start_track_id: str | None = None
        self.end_track_id: str | None = None
        self.interaction_lock = asyncio.Lock()
        self.add_item(QueueRangeBoundarySelect(self, "start", row=0))
        self.add_item(QueueRangeBoundarySelect(self, "end", row=1))
        self.confirm_button = QueueRangeDeleteButton(self)
        self.add_item(self.confirm_button)

    def make_selection_content(self, state: GuildMusicState) -> str:
        return (
            "삭제할 구간의 시작 곡과 끝 곡을 선택한 뒤 확인 버튼을 누르세요.\n"
            f"시작: {describe_queue_selection(state, self.start_track_id)}\n"
            f"끝: {describe_queue_selection(state, self.end_track_id)}"
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await ensure_same_voice_channel(interaction, get_state(self.guild_id))

    async def delete_selected_range(self, interaction: discord.Interaction) -> None:
        state = get_state(self.guild_id)
        accepted_voice = state.voice
        start_track_id = self.start_track_id
        end_track_id = self.end_track_id
        await interaction.response.defer()
        refresh_panel = False
        authorization_error: str | None = None
        try:
            async with self.interaction_lock:
                if self.is_finished():
                    return

                if start_track_id is None or end_track_id is None:
                    await interaction.edit_original_response(
                        content=self.make_selection_content(state),
                        view=self,
                    )
                    return

                async with state.lock:
                    if state.voice is not accepted_voice:
                        authorization_error = (
                            "재생 상태가 변경되어 조작이 취소됐어요. 다시 시도해 주세요."
                        )
                    else:
                        member_channel = getattr(
                            getattr(interaction.user, "voice", None),
                            "channel",
                            None,
                        )
                        if (
                            accepted_voice is None
                            or not accepted_voice.is_connected()
                            or member_channel != accepted_voice.channel
                        ):
                            authorization_error = (
                                "봇과 같은 음성 채널에 들어와야 조작할 수 있어요."
                            )

                    if authorization_error is None:
                        result = remove_queued_track_range_by_ids(
                            state,
                            start_track_id,
                            end_track_id,
                        )
                    else:
                        result = None

                if authorization_error is None and result is None:
                    replacement_view = (
                        QueueRangeDeleteView(self.guild_id)
                        if state.queue
                        else None
                    )
                    await interaction.edit_original_response(
                        content=(
                            "대기열이 변경되어 선택한 곡을 찾을 수 없어요. "
                            "삭제할 구간을 다시 선택해 주세요."
                        ),
                        embed=make_queue_embed(state),
                        view=replacement_view,
                    )
                    self.stop()
                    if replacement_view is not None:
                        schedule_queue_message_cleanup(
                            state,
                            interaction.message,
                            EPHEMERAL_RESPONSE_DELETE_SECONDS,
                        )
                    return

                if result is not None:
                    removed, start_index, end_index = result
                    schedule_autoplay_refill(self.guild_id)
                    refresh_panel = state.current is not None
                    await interaction.edit_original_response(
                        content=(
                            f"대기열 {start_index + 1}~{end_index + 1}번, "
                            f"{len(removed)}곡을 삭제했어요."
                        ),
                        embed=make_queue_embed(state),
                        view=None,
                    )
                    self.stop()
                    schedule_queue_message_cleanup(
                        state,
                        interaction.message,
                        QUEUE_DELETE_RESPONSE_DELETE_SECONDS,
                    )
        finally:
            if refresh_panel:
                await update_control_panel(self.guild_id, state)

        if authorization_error is not None:
            await send_ephemeral_followup(interaction, authorization_error)


def find_skip_to_last_target(state: GuildMusicState) -> Track | None:
    return next(
        (
            track
            for track in reversed(state.queue)
            if track.requester_id is not None
        ),
        state.queue[-1] if state.queue else None,
    )


class MusicControlView(discord.ui.View):
    def __init__(
        self,
        guild_id: int,
        *,
        disabled: bool = False,
    ):
        super().__init__(timeout=None)
        self.guild_id = guild_id
        self._sync_buttons(get_state(guild_id), disabled=disabled)

    def _sync_buttons(
        self,
        state: GuildMusicState,
        *,
        disabled: bool,
    ) -> None:
        for child in self.children:
            if not isinstance(child, discord.ui.Button):
                continue
            if child.custom_id == AUTOPLAY_BUTTON_CUSTOM_ID:
                child.label = f"자동재생: {'켜짐' if state.autoplay_enabled else '꺼짐'}"
                child.style = (
                    discord.ButtonStyle.success
                    if state.autoplay_enabled
                    else discord.ButtonStyle.secondary
                )
                child.disabled = False
            elif child.custom_id == RECENT_PLAYBACK_BUTTON_CUSTOM_ID:
                child.disabled = False
            else:
                child.disabled = disabled

    def get_state(self) -> GuildMusicState:
        return get_state(self.guild_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        custom_id = (interaction.data or {}).get("custom_id")
        if custom_id == RECENT_PLAYBACK_BUTTON_CUSTOM_ID:
            return True
        if custom_id == AUTOPLAY_BUTTON_CUSTOM_ID:
            state = self.get_state()
            if state.voice and state.voice.is_connected():
                return await ensure_same_voice_channel(interaction, state)

            member_channel = getattr(
                getattr(interaction.user, "voice", None),
                "channel",
                None,
            )
            if member_channel is not None:
                return True

            await send_ephemeral_response(
                interaction,
                "먼저 음성 채널에 들어가 주세요.",
            )
            return False

        return await ensure_same_voice_channel(interaction, self.get_state())

    async def edit_panel(
        self,
        interaction: discord.Interaction,
        *,
        refresh_canonical: bool = False,
    ) -> bool:
        state = self.get_state()
        clicked_message_id = getattr(interaction.message, "id", None)
        clicked_panel_updated = False
        try:
            if not interaction.response.is_done():
                await interaction.response.defer()
            async with state.control_panel_lock:
                if self.is_finished():
                    return False
                if state.current is None:
                    embed = make_idle_player_embed()
                    view = MusicControlView(self.guild_id, disabled=True)
                else:
                    embed = make_player_embed(state.current, state)
                    view = MusicControlView(self.guild_id)
                await interaction.edit_original_response(embed=embed, view=view)
                control_message_id = getattr(state.control_message, "id", None)
                clicked_is_current = (
                    clicked_message_id is not None
                    and clicked_message_id == control_message_id
                )
                if clicked_is_current:
                    replace_control_panel_view(
                        state,
                        view,
                        message_id=clicked_message_id,
                    )
            clicked_panel_updated = True
        finally:
            if refresh_canonical:
                control_message_id = getattr(state.control_message, "id", None)
                clicked_is_current = (
                    clicked_message_id is not None
                    and clicked_message_id == control_message_id
                )
                if not clicked_panel_updated or not clicked_is_current:
                    await update_control_panel(
                        self.guild_id,
                        state,
                        require_control_view=True,
                    )
        return clicked_panel_updated

    @discord.ui.button(
        label="재생/일시정지",
        emoji="⏯️",
        style=discord.ButtonStyle.secondary,
        custom_id="music:pause_resume",
        row=0,
    )
    async def pause_resume(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        state = self.get_state()
        voice = state.voice
        if voice is None:
            await send_ephemeral_response(interaction, "봇이 음성 채널에 없어요.")
            return
        if not voice.is_paused() and not voice.is_playing():
            await send_ephemeral_response(interaction, "지금 재생 중인 곡이 없어요.")
            return

        await interaction.response.defer()
        if state.voice is not voice:
            await send_ephemeral_followup(
                interaction,
                "재생 상태가 변경되어 조작을 취소했어요. 다시 시도해 주세요.",
            )
            return
        if not await ensure_same_voice_channel(interaction, state):
            return

        if voice.is_paused():
            voice.resume()
        elif voice.is_playing():
            voice.pause()
        else:
            await send_ephemeral_followup(interaction, "지금 재생 중인 곡이 없어요.")
            return

        await self.edit_panel(interaction)

    @discord.ui.button(
        label="스킵",
        emoji="⏭️",
        style=discord.ButtonStyle.primary,
        custom_id="music:skip",
        row=0,
    )
    async def skip(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        state = self.get_state()
        voice = state.voice
        track = state.current
        generation = state.playback_generation
        if (
            voice is None
            or track is None
            or not (voice.is_playing() or voice.is_paused())
        ):
            await send_ephemeral_response(interaction, "스킵할 곡이 없어요.")
            return

        await interaction.response.defer()
        if (
            state.voice is not voice
            or state.current is not track
            or state.playback_generation != generation
        ):
            await send_ephemeral_followup(
                interaction,
                "재생 상태가 변경되어 조작을 취소했어요. 다시 시도해 주세요.",
            )
            return

        member_channel = getattr(
            getattr(interaction.user, "voice", None),
            "channel",
            None,
        )
        if not voice.is_connected() or member_channel != voice.channel:
            await send_ephemeral_followup(
                interaction,
                "봇과 같은 음성 채널에 들어와야 조작할 수 있어요.",
            )
            return

        if not (voice.is_playing() or voice.is_paused()):
            await send_ephemeral_followup(interaction, "스킵할 곡이 없어요.")
            return

        state.skip_requested = True
        voice.stop()
        await send_ephemeral_followup(interaction, "다음 곡으로 넘어갈게요.")

    @discord.ui.button(
        label="마지막 곡 재생",
        emoji="⏩",
        style=discord.ButtonStyle.primary,
        custom_id="music:skip_to_last",
        row=0,
    )
    async def skip_to_last(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        state = self.get_state()
        voice = state.voice
        current_track = state.current
        generation = state.playback_generation
        if (
            voice is None
            or current_track is None
            or not (voice.is_playing() or voice.is_paused())
        ):
            await send_ephemeral_response(interaction, "스킵할 곡이 없어요.")
            return

        target_track = find_skip_to_last_target(state)
        if target_track is None:
            await send_ephemeral_response(interaction, "넘어갈 대기 곡이 없어요.")
            return

        await interaction.response.defer()
        error_message: str | None = None
        skipped_count = 0
        async with state.lock:
            if (
                state.voice is not voice
                or state.current is not current_track
                or state.playback_generation != generation
            ):
                error_message = (
                    "재생 상태가 변경되어 조작을 취소했어요. 다시 시도해 주세요."
                )
            else:
                member_channel = getattr(
                    getattr(interaction.user, "voice", None),
                    "channel",
                    None,
                )
                if not voice.is_connected() or member_channel != voice.channel:
                    error_message = (
                        "봇과 같은 음성 채널에 들어와야 조작할 수 있어요."
                    )
                elif not (voice.is_playing() or voice.is_paused()):
                    error_message = "스킵할 곡이 없어요."
                else:
                    removed_tracks = remove_queued_tracks_before_id(
                        state,
                        target_track.track_id,
                    )
                    if removed_tracks is None:
                        error_message = (
                            "대기열 상태가 변경되어 조작을 취소했어요. "
                            "다시 시도해 주세요."
                        )
                    else:
                        for removed_track in removed_tracks:
                            if removed_track.requester_id is None:
                                remember_autoplay_track(state, removed_track)
                        cancel_autoplay_refill(state)
                        clear_autoplay_candidate_pool(state)
                        state.skip_requested = True
                        skipped_count = len(removed_tracks) + 1
                        voice.stop()

        if error_message is not None:
            await send_ephemeral_followup(interaction, error_message)
            return
        await send_ephemeral_followup(
            interaction,
            f"마지막 곡으로 바로 넘어갈게요. {skipped_count}곡을 건너뛰었어요.",
        )

    @discord.ui.button(
        label="대기열 마지막 곡으로",
        emoji="⏬",
        style=discord.ButtonStyle.primary,
        custom_id="music:skip_queue_to_last",
        row=0,
    )
    async def skip_queue_to_last(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        state = self.get_state()
        voice = state.voice
        if voice is None:
            await send_ephemeral_response(interaction, "봇이 음성 채널에 없어요.")
            return

        target_track = find_skip_to_last_target(state)
        if target_track is None:
            await send_ephemeral_response(interaction, "넘어갈 대기 곡이 없어요.")
            return
        if state.queue[0] is target_track:
            await send_ephemeral_response(
                interaction,
                "이미 마지막 곡이 다음 곡이에요.",
            )
            return

        await interaction.response.defer()
        error_message: str | None = None
        removed_tracks: list[Track] | None = None
        async with state.lock:
            member_channel = getattr(
                getattr(interaction.user, "voice", None),
                "channel",
                None,
            )
            if state.voice is not voice:
                error_message = (
                    "재생 상태가 변경되어 조작을 취소했어요. 다시 시도해 주세요."
                )
            elif not voice.is_connected() or member_channel != voice.channel:
                error_message = "봇과 같은 음성 채널에 들어와야 조작할 수 있어요."
            else:
                removed_tracks = remove_queued_tracks_before_id(
                    state,
                    target_track.track_id,
                )
                if removed_tracks is None:
                    error_message = (
                        "대기열 상태가 변경되어 조작을 취소했어요. "
                        "다시 시도해 주세요."
                    )
                else:
                    for removed_track in removed_tracks:
                        if removed_track.requester_id is None:
                            remember_autoplay_track(state, removed_track)

        if error_message is not None or not removed_tracks:
            await send_ephemeral_followup(
                interaction,
                error_message or "이미 마지막 곡이 다음 곡이에요.",
            )
            return

        schedule_autoplay_refill(self.guild_id)
        try:
            await send_ephemeral_followup(
                interaction,
                f"현재 곡은 그대로 두고 대기열 {len(removed_tracks)}곡을 건너뛰었어요. "
                f"다음 곡: `{target_track.title}`",
            )
        finally:
            if state.current is not None:
                await update_control_panel(self.guild_id, state)

    @discord.ui.button(
        label="정지",
        emoji="⏹️",
        style=discord.ButtonStyle.danger,
        custom_id="music:stop",
        row=0,
    )
    async def stop(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        state = self.get_state()
        voice = state.voice
        generation = state.playback_generation
        await interaction.response.defer()
        if state.voice is not voice or state.playback_generation != generation:
            await send_ephemeral_followup(
                interaction,
                "재생 상태가 변경되어 조작이 취소됐어요. 다시 시도해 주세요.",
            )
            return

        member_channel = getattr(
            getattr(interaction.user, "voice", None),
            "channel",
            None,
        )
        if (
            voice is None
            or not voice.is_connected()
            or member_channel != voice.channel
        ):
            await send_ephemeral_followup(
                interaction,
                "봇과 같은 음성 채널에 들어와야 조작할 수 있어요.",
            )
            return

        stop_playback(state, self.guild_id)
        update_idle_voice_disconnect(state, self.guild_id)
        clicked_message_id = getattr(interaction.message, "id", None)
        clicked_panel_updated = False
        try:
            clicked_panel_updated = await self.edit_panel(interaction)
        finally:
            control_message_id = getattr(state.control_message, "id", None)
            clicked_is_current = (
                clicked_message_id is not None
                and clicked_message_id == control_message_id
            )
            if not clicked_panel_updated or not clicked_is_current:
                await show_idle_panel(
                    self.guild_id,
                    state,
                    require_control_view=True,
                )

    @discord.ui.button(
        label="반복",
        emoji="🔁",
        style=discord.ButtonStyle.secondary,
        custom_id="music:repeat",
        row=1,
    )
    async def repeat(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        state = self.get_state()
        accepted_voice = state.voice
        accepted_track = state.current
        accepted_generation = state.playback_generation
        await interaction.response.defer()
        if (
            state.voice is not accepted_voice
            or self.is_finished()
            or state.current is not accepted_track
            or state.playback_generation != accepted_generation
        ):
            await send_ephemeral_followup(
                interaction,
                "재생 상태가 변경되어 조작을 취소했어요. 다시 시도해 주세요.",
            )
            return

        member_channel = getattr(
            getattr(interaction.user, "voice", None),
            "channel",
            None,
        )
        if (
            accepted_voice is None
            or not accepted_voice.is_connected()
            or member_channel != accepted_voice.channel
        ):
            await send_ephemeral_followup(
                interaction,
                "봇과 같은 음성 채널에 들어와야 조작할 수 있어요.",
            )
            return

        state.repeat_one = not state.repeat_one
        await self.edit_panel(interaction, refresh_canonical=True)

    @discord.ui.button(
        label="셔플",
        emoji="🔀",
        style=discord.ButtonStyle.secondary,
        custom_id="music:shuffle",
        row=1,
    )
    async def shuffle(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        state = self.get_state()
        accepted_voice = state.voice
        accepted_generation = state.playback_generation
        await interaction.response.defer()
        if (
            state.voice is not accepted_voice
            or self.is_finished()
            or state.playback_generation != accepted_generation
        ):
            await send_ephemeral_followup(
                interaction,
                "재생 상태가 변경되어 조작을 취소했어요. 다시 시도해 주세요.",
            )
            return

        member_channel = getattr(
            getattr(interaction.user, "voice", None),
            "channel",
            None,
        )
        if (
            accepted_voice is None
            or not accepted_voice.is_connected()
            or member_channel != accepted_voice.channel
        ):
            await send_ephemeral_followup(
                interaction,
                "봇과 같은 음성 채널에 들어와야 조작할 수 있어요.",
            )
            return

        tracks = list(state.queue)
        random.shuffle(tracks)
        state.queue = deque(tracks)
        await self.edit_panel(interaction, refresh_canonical=True)

    @discord.ui.button(
        label="대기열 삭제",
        emoji="📋",
        style=discord.ButtonStyle.secondary,
        custom_id="music:queue",
        row=1,
    )
    async def queue(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        state = self.get_state()
        await send_queue_management_response(
            interaction,
            self.guild_id,
            embed=make_queue_embed(state),
            view=QueueManageView(self.guild_id) if state.queue else None,
        )

    @discord.ui.button(
        label="구간 삭제",
        emoji="✂️",
        style=discord.ButtonStyle.secondary,
        custom_id="music:queue_range",
        row=1,
    )
    async def queue_range(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        state = self.get_state()
        view = QueueRangeDeleteView(self.guild_id) if state.queue else None
        await send_queue_management_response(
            interaction,
            self.guild_id,
            content=(
                view.make_selection_content(state)
                if view
                else "대기열이 비어 있어요."
            ),
            embed=make_queue_embed(state),
            view=view,
        )

    @discord.ui.button(
        label="자동재생: 꺼짐",
        emoji="♾️",
        style=discord.ButtonStyle.secondary,
        custom_id=AUTOPLAY_BUTTON_CUSTOM_ID,
        row=2,
    )
    async def autoplay(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        state = self.get_state()
        accepted_voice = state.voice
        accepted_voice_connected = bool(
            accepted_voice and accepted_voice.is_connected()
        )
        await interaction.response.defer()
        if state.voice is not accepted_voice or self.is_finished():
            await send_ephemeral_followup(
                interaction,
                "재생 상태가 변경되어 조작을 취소했어요. 다시 시도해 주세요.",
            )
            return

        accepted_voice_connected_now = bool(
            accepted_voice and accepted_voice.is_connected()
        )
        member_channel = getattr(
            getattr(interaction.user, "voice", None),
            "channel",
            None,
        )
        if accepted_voice_connected or accepted_voice_connected_now:
            if (
                not accepted_voice_connected_now
                or accepted_voice is None
                or member_channel != accepted_voice.channel
            ):
                await send_ephemeral_followup(
                    interaction,
                    "봇과 같은 음성 채널에 들어와야 조작할 수 있어요.",
                )
                return
        elif member_channel is None:
            await send_ephemeral_followup(
                interaction,
                "먼저 음성 채널에 들어가 주세요.",
            )
            return

        state.autoplay_enabled = not state.autoplay_enabled
        set_autoplay_enabled(self.guild_id, state.autoplay_enabled)
        if state.autoplay_enabled:
            clear_autoplay_candidate_pool(state)
            schedule_autoplay_refill(self.guild_id)
        else:
            cancel_autoplay_refill(state)
            clear_autoplay_candidate_pool(state)
        await self.edit_panel(interaction, refresh_canonical=True)

    @discord.ui.button(
        label="최근 재생",
        emoji="🕘",
        style=discord.ButtonStyle.secondary,
        custom_id=RECENT_PLAYBACK_BUTTON_CUSTOM_ID,
        row=2,
    )
    async def recent_playback(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        entries = get_recent_playbacks(self.get_state())
        await send_ephemeral_response(
            interaction,
            embed=make_recent_playback_embed(entries),
            delete_after=RECENT_PLAYBACK_DELETE_SECONDS,
        )


async def run_lyrics_job(function: Callable[..., T], *args: object) -> T:
    if lyrics_executor_closing:
        raise asyncio.CancelledError
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        lyrics_executor,
        functools.partial(function, *args),
    )


async def get_native_metadata_lyrics(track: Track) -> str | None:
    if not NATIVE_METADATA_LYRICS:
        return None
    language = get_native_metadata_language(track)
    if language is None:
        return None
    try:
        song = await asyncio.wait_for(
            run_lyrics_job(lookup_native_song, track, language),
            timeout=LYRICS_LOOKUP_TIMEOUT_SECONDS + 2,
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        logger.warning(
            "iTunes %s metadata lookup failed for %s: %s",
            language,
            track.title,
            error,
        )
        return None
    if song is None or song == (track.song_name, track.artist):
        return None

    song_name, artist = song
    native_track = dataclasses.replace(
        track,
        title=song_name,
        song_name=song_name,
        artist=artist,
    )
    try:
        lyrics = await asyncio.wait_for(
            run_lyrics_job(lookup_track_lyrics, native_track),
            timeout=LYRICS_LOOKUP_TIMEOUT_SECONDS + 2,
        )
    except (asyncio.TimeoutError, LyricsLookupError) as error:
        logger.warning("LRCLIB lookup failed for %s: %s", song_name, error)
        return None
    if lyrics:
        logger.info(
            "LRCLIB matched lyrics for %s with %s metadata %s / %s",
            track.title,
            language,
            song_name,
            artist,
        )
    return lyrics


async def get_track_lyrics(track: Track) -> str | None:
    if track.lyrics_loaded:
        return track.lyrics

    lyrics: str | None = None
    try:
        lyrics = await asyncio.wait_for(
            run_lyrics_job(lookup_track_lyrics, track),
            timeout=LYRICS_LOOKUP_TIMEOUT_SECONDS + 2,
        )
    except (asyncio.TimeoutError, LyricsLookupError) as error:
        logger.warning("LRCLIB lookup failed for %s: %s", track.title, error)
    else:
        if not lyrics:
            # English YouTube metadata romanizes many Japanese songs, which
            # LRCLIB lists under their native title and artist.
            lyrics = await get_native_metadata_lyrics(track)

    if lyrics:
        track.lyrics_source = "LRCLIB"

    track.lyrics = lyrics
    track.lyrics_loaded = True
    return lyrics


def cancel_lyrics_publish(state: GuildMusicState) -> None:
    task = state.lyrics_task
    if task and not task.done():
        task.cancel()
    state.lyrics_task = None


async def clear_lyrics_message(guild_id: int, state: GuildMusicState) -> None:
    message = state.lyrics_message
    state.lyrics_message = None
    if message is not None:
        await delete_music_channel_message(guild_id, message)


def schedule_lyrics_message_cleanup(guild_id: int, state: GuildMusicState) -> None:
    message = state.lyrics_message
    state.lyrics_message = None
    if message is not None and not bot_shutdown_started:
        create_housekeeping_task(delete_music_channel_message(guild_id, message))


def track_is_current(guild_id: int, track: Track) -> bool:
    state = music_states.get(guild_id)
    return state is not None and state.current is track


async def upsert_lyrics_message(
    guild_id: int,
    state: GuildMusicState,
    track: Track,
    description: str,
    *,
    attachment_lyrics: str | None = None,
) -> discord.Message | None:
    channel = resolve_control_panel_channel(guild_id, state)
    if channel is None or state.current is not track:
        return None

    message = state.lyrics_message
    if message is not None:
        message_channel_id = getattr(getattr(message, "channel", None), "id", None)
        channel_id = getattr(channel, "id", None)
        if (
            message_channel_id is not None
            and channel_id is not None
            and message_channel_id != channel_id
        ):
            await delete_music_channel_message(guild_id, message)
            state.lyrics_message = None
            message = None

    embed = make_lyrics_embed(track, description)
    if message is not None:
        attachments = (
            [make_lyrics_file(attachment_lyrics)]
            if attachment_lyrics is not None
            else []
        )
        try:
            edited_message = await message.edit(
                content=None,
                embed=embed,
                attachments=attachments,
            )
        except discord.NotFound:
            state.lyrics_message = None
            message = None
        except discord.Forbidden:
            logger.warning(
                "Missing permission to edit lyrics in guild %s",
                guild_id,
            )
            return None
        except discord.HTTPException:
            logger.exception("Failed to edit lyrics in guild %s", guild_id)
            return None
        else:
            if state.current is not track:
                await delete_music_channel_message(
                    guild_id,
                    edited_message or message,
                )
                return None
            state.lyrics_message = edited_message or message
            return state.lyrics_message

    send_options: dict[str, object] = {
        "embed": embed,
        "silent": is_silent_music_channel(channel),
    }
    if attachment_lyrics is not None:
        send_options["file"] = make_lyrics_file(attachment_lyrics)
    try:
        message = await channel.send(**send_options)
    except discord.Forbidden:
        logger.warning("Missing permission to send lyrics in guild %s", guild_id)
        return None
    except discord.HTTPException:
        logger.exception("Failed to send lyrics in guild %s", guild_id)
        return None

    if state.current is not track:
        await delete_music_channel_message(guild_id, message)
        return None
    state.lyrics_message = message
    return message


def schedule_lyrics_publish(
    guild_id: int,
    track: Track,
) -> tuple[asyncio.Task[None] | None, bool]:
    if bot_shutdown_started:
        return None, False
    state = get_state(guild_id)
    if state.lyrics_task and not state.lyrics_task.done():
        if state.current is track:
            return state.lyrics_task, False
        state.lyrics_task.cancel()

    task = asyncio.create_task(publish_current_lyrics(guild_id, track))
    state.lyrics_task = task
    return task, True


async def publish_current_lyrics(guild_id: int, track: Track) -> None:
    state = get_state(guild_id)
    current_task = asyncio.current_task()
    try:
        await upsert_lyrics_message(
            guild_id,
            state,
            track,
            "가사를 찾고 있어요...",
        )
        lyrics = await get_track_lyrics(track)
        if state.current is not track:
            return
        if not lyrics:
            await upsert_lyrics_message(guild_id, state, track, "미제공")
        elif len(lyrics) <= LYRICS_INLINE_LIMIT:
            await upsert_lyrics_message(guild_id, state, track, lyrics)
        else:
            await upsert_lyrics_message(
                guild_id,
                state,
                track,
                "가사가 길어 전체 원문을 첨부했어요.",
                attachment_lyrics=lyrics,
            )

    except asyncio.CancelledError:
        raise
    finally:
        if state.lyrics_task is current_task:
            state.lyrics_task = None


def cancel_autoplay_refill(state: GuildMusicState) -> None:
    task = state.autoplay_task
    if task and not task.done():
        task.cancel()
    state.autoplay_task = None


def schedule_autoplay_refill(
    guild_id: int,
) -> tuple[asyncio.Task[None] | None, bool]:
    if bot_shutdown_started:
        return None, False
    state = get_state(guild_id)
    if not autoplay_can_refill(state, state.playback_generation):
        return None, False

    seed = get_autoplay_seed(state)
    if seed is None:
        return None, False

    if state.autoplay_task and not state.autoplay_task.done():
        return state.autoplay_task, False

    task = asyncio.create_task(
        refill_autoplay_queue(
            guild_id,
            state.playback_generation,
            seed,
        )
    )
    state.autoplay_task = task
    return task, True


async def refill_autoplay_queue(
    guild_id: int,
    generation: int,
    fallback_seed: Track,
) -> None:
    state = get_state(guild_id)
    current_task = asyncio.current_task()
    starting_track_id = state.current.track_id if state.current else None
    added_track = False
    failure_count = 0
    successful_fetch_in_cycle = False
    # Filling several tracks in a burst would edit the panel once per track
    # and hit Discord's message edit rate limit, so refresh it once before a
    # slow search and once when the refill ends.
    panel_stale = False

    async def refresh_stale_panel() -> None:
        nonlocal panel_stale
        if (
            panel_stale
            and state.current is not None
            and generation == state.playback_generation
        ):
            await update_control_panel(guild_id, state)
        panel_stale = False

    try:
        while autoplay_can_refill(state, generation):
            seed = get_autoplay_seed(state) or fallback_seed
            fallback_seed = seed
            hard_excluded_keys = get_track_identity_keys(seed)
            candidate: Track | None = None
            candidate_from_pool = False
            requested_candidate_count: int | None = None
            fetched_considered_count = 0
            fetched_recent_count = 0
            fetched_eligible_count: int | None = None
            fetched_cached_count = 0
            next_candidate_count = clamp_auto_count(AUTOPLAY_REFILL_CANDIDATES)
            deferred_refill_context: tuple[str | None, tuple[str, ...]] | None = None
            should_start = False
            async with state.lock:
                if not autoplay_can_refill(state, generation):
                    return
                cached_candidates = list(state.autoplay_candidate_pool)
                candidate = consume_autoplay_candidate(
                    state,
                    hard_excluded_keys,
                    now=time.monotonic(),
                )
                if cached_candidates:
                    log_autoplay_selection(
                        state, cached_candidates, [candidate] if candidate else [],
                        guild_id=guild_id, seed=seed, source="cache",
                        recent_penalty=None, now=time.monotonic(),
                    )
                if candidate is not None:
                    candidate_from_pool = True
                    state.queue.append(candidate)
                    added_track = True
                    failure_count = 0
                    voice = state.voice
                    should_start = (
                        state.current is None
                        and voice is not None
                        and voice.is_connected()
                        and not voice.is_playing()
                        and not voice.is_paused()
                    )
                elif successful_fetch_in_cycle:
                    return
                else:
                    requested_candidate_count = clamp_auto_count(
                        state.autoplay_next_fetch_limit
                        or AUTOPLAY_REFILL_CANDIDATES
                    )
                    state.autoplay_next_fetch_limit = None

            if candidate is None:
                await refresh_stale_panel()
                try:
                    candidates = await extract_auto_tracks_from_seed(
                        seed,
                        "자동재생",
                        requested_candidate_count
                        or clamp_auto_count(AUTOPLAY_REFILL_CANDIDATES),
                        job_kind=YtdlJobKind.AUTOPLAY,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    retry_delay = get_autoplay_retry_delay(failure_count)
                    failure_count += 1
                    if isinstance(exc, YouTubeCircuitOpenError):
                        retry_delay = max(retry_delay, exc.retry_after_seconds)
                    log_autoplay_event(
                        "search_failed", guild_id=guild_id,
                        seed=describe_autoplay_track(seed),
                        error_type=type(exc).__name__,
                        retry_delay_seconds=retry_delay,
                    )
                    logger.warning(
                        "Autoplay search failed in guild %s; "
                        "retrying in %s seconds: %s",
                        guild_id,
                        retry_delay,
                        exc,
                    )
                    await asyncio.sleep(retry_delay)
                    continue

                successful_fetch_in_cycle = True
                if not autoplay_can_refill(state, generation):
                    return

                async with state.lock:
                    if not autoplay_can_refill(state, generation):
                        return
                    selection_time = time.monotonic()
                    (
                        fetched_recent_count,
                        fetched_considered_count,
                    ) = get_autoplay_recent_overlap_counts(
                        state,
                        candidates,
                        hard_excluded_keys,
                        now=selection_time,
                    )
                    recent_penalty = get_autoplay_recent_penalty(
                        fetched_recent_count,
                        fetched_considered_count,
                    )
                    next_candidate_count = clamp_auto_count(
                        get_autoplay_refill_candidate_count(
                            AUTOPLAY_REFILL_CANDIDATES,
                            fetched_recent_count,
                            fetched_considered_count,
                        )
                    )
                    base_candidate_count = clamp_auto_count(
                        AUTOPLAY_REFILL_CANDIDATES
                    )
                    state.autoplay_next_fetch_limit = (
                        next_candidate_count
                        if next_candidate_count > base_candidate_count
                        else None
                    )
                    selected_candidates = select_autoplay_candidates(
                        state,
                        candidates,
                        hard_excluded_keys,
                        limit=AUTOPLAY_CANDIDATE_POOL_CAP + 1,
                        recent_penalty=recent_penalty,
                        now=selection_time,
                    )
                    log_autoplay_selection(
                        state, candidates, selected_candidates,
                        guild_id=guild_id, seed=seed, source="search",
                        recent_penalty=recent_penalty, now=selection_time,
                    )
                    fetched_eligible_count = len(selected_candidates)
                    if selected_candidates:
                        candidate = selected_candidates[0]
                        state.queue.append(candidate)
                        replace_autoplay_candidate_pool(
                            state,
                            selected_candidates[1:],
                        )
                        fetched_cached_count = len(state.autoplay_candidate_pool)
                        added_track = True
                        failure_count = 0
                        voice = state.voice
                        should_start = (
                            state.current is None
                            and voice is not None
                            and voice.is_connected()
                            and not voice.is_playing()
                            and not voice.is_paused()
                        )
                    else:
                        replace_autoplay_candidate_pool(state, [])
                        if state.queue:
                            deferred_refill_context = (
                                state.current.track_id if state.current else None,
                                tuple(track.track_id for track in state.queue),
                            )

            if fetched_eligible_count is not None:
                overlap_ratio = (
                    fetched_recent_count / fetched_considered_count
                    if fetched_considered_count
                    else 0.0
                )
                logger.info(
                    "Autoplay candidate fetch in guild %s for %s: "
                    "requested=%s considered=%s recent=%s overlap=%.2f "
                    "next=%s eligible=%s selected=%s score=%s quality=%s "
                    "source_index=%s cached=%s",
                    guild_id,
                    seed.title,
                    requested_candidate_count,
                    fetched_considered_count,
                    fetched_recent_count,
                    overlap_ratio,
                    next_candidate_count,
                    fetched_eligible_count,
                    candidate.title if candidate is not None else None,
                    getattr(candidate, "_autoplay_selection_score", None),
                    getattr(candidate, "_autoplay_score", None),
                    getattr(candidate, "_autoplay_source_index", None),
                    fetched_cached_count,
                )

            if candidate is None:
                if deferred_refill_context is not None:
                    logger.info(
                        "Autoplay waiting without a new search in guild %s "
                        "until the playback seed changes",
                        guild_id,
                    )
                    while autoplay_can_refill(state, generation):
                        await asyncio.sleep(AUTOPLAY_SEED_CHANGE_POLL_SECONDS)
                        current_context = (
                            state.current.track_id if state.current else None,
                            tuple(track.track_id for track in state.queue),
                        )
                        if current_context == deferred_refill_context:
                            continue
                        if not autoplay_can_refill(state, generation):
                            return
                        await asyncio.sleep(AUTOPLAY_START_DELAY_SECONDS)
                        break
                    else:
                        return
                    successful_fetch_in_cycle = False
                    continue
                retry_delay = get_autoplay_retry_delay(failure_count)
                failure_count += 1
                logger.warning(
                    "Autoplay found no eligible candidate in guild %s; "
                    "retrying in %s seconds",
                    guild_id,
                    retry_delay,
                )
                await asyncio.sleep(retry_delay)
                successful_fetch_in_cycle = False
                continue

            if candidate_from_pool:
                logger.debug(
                    "Autoplay queued cached candidate %s in guild %s: "
                    "score=%s quality=%s source_index=%s cached=%s",
                    candidate.title,
                    guild_id,
                    getattr(candidate, "_autoplay_selection_score", None),
                    getattr(candidate, "_autoplay_score", None),
                    getattr(candidate, "_autoplay_source_index", None),
                    len(state.autoplay_candidate_pool),
                )
            panel_stale = True

            if should_start:
                advance_task = state.advance_task
                if advance_task and advance_task is not current_task:
                    try:
                        await asyncio.shield(advance_task)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception(
                            "Playback advance failed before autoplay restart in guild %s",
                            guild_id,
                        )

                voice = state.voice
                if (
                    generation == state.playback_generation
                    and state.current is None
                    and state.queue
                    and voice is not None
                    and voice.is_connected()
                    and not voice.is_playing()
                    and not voice.is_paused()
                ):
                    schedule_play_next(guild_id)
                return
    except asyncio.CancelledError:
        panel_stale = False
        raise
    finally:
        await refresh_stale_panel()
        if state.autoplay_task is current_task:
            state.autoplay_task = None
            current_track_id = state.current.track_id if state.current else None
            if (
                not bot_shutdown_started
                and added_track
                and not successful_fetch_in_cycle
                and current_track_id != starting_track_id
            ):
                schedule_autoplay_refill(guild_id)


def cancel_noncritical_tasks(state: GuildMusicState) -> None:
    task = state.noncritical_task
    if task and not task.done():
        task.cancel()
    state.noncritical_task = None


def cancel_stream_prefetch(state: GuildMusicState) -> None:
    task = state.stream_prefetch_task
    if task and not task.done():
        task.cancel()
    state.stream_prefetch_task = None
    state.stream_prefetch_track = None


def schedule_next_stream_prefetch(
    guild_id: int,
    track: Track,
) -> asyncio.Task[None] | None:
    if bot_shutdown_started or NEXT_STREAM_PREFETCH_LEAD_SECONDS <= 0:
        return None
    state = get_state(guild_id)
    cancel_stream_prefetch(state)
    task = asyncio.create_task(
        prefetch_next_track_stream(guild_id, state.playback_generation, track)
    )
    state.stream_prefetch_task = task
    return task


async def prefetch_next_track_stream(
    guild_id: int,
    generation: int,
    track: Track,
) -> None:
    """Resolve the next queued track's stream shortly before ``track`` ends."""
    state = get_state(guild_id)
    current_task = asyncio.current_task()
    lead_seconds = NEXT_STREAM_PREFETCH_LEAD_SECONDS
    next_track: Track | None = None
    try:
        delay_seconds = max(0.0, float(track.duration or 0) - lead_seconds)
        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        if (
            generation != state.playback_generation
            or state.current is not track
            or not state.queue
        ):
            return
        next_track = state.queue[0]
        state.stream_prefetch_track = next_track
        await resolve_track_stream(
            next_track,
            # Keep a margin for pauses and a late switch to the next track.
            min_remaining_seconds=lead_seconds * 2,
            label="next stream prefetch",
            job_kind=YtdlJobKind.USER_REQUEST,
        )
    except asyncio.CancelledError:
        raise
    except Exception as error:
        # The normal resolve at the switch handles retries and YouTube blocks.
        logger.info(
            "Next stream prefetch failed for %s: %s",
            next_track.title if next_track else "unknown",
            str(error).splitlines()[0][:200] if str(error) else type(error).__name__,
        )
    finally:
        if state.stream_prefetch_task is current_task:
            state.stream_prefetch_task = None
            state.stream_prefetch_track = None


async def wait_for_stream_prefetch(state: GuildMusicState, track: Track) -> None:
    """Let an in-flight prefetch of ``track`` finish instead of resolving twice."""
    task = state.stream_prefetch_task
    if task is None or task.done() or state.stream_prefetch_track is not track:
        return
    # asyncio.wait does not raise if the prefetch itself gets cancelled.
    await asyncio.wait({task})


def schedule_noncritical_tasks(
    guild_id: int,
    track: Track,
) -> tuple[asyncio.Task[None] | None, bool]:
    if bot_shutdown_started:
        return None, False
    state = get_state(guild_id)
    if state.noncritical_task and not state.noncritical_task.done():
        return state.noncritical_task, False

    task = asyncio.create_task(
        start_noncritical_tasks(
            guild_id,
            state.playback_generation,
            track,
        )
    )
    state.noncritical_task = task
    return task, True


async def start_noncritical_tasks(
    guild_id: int,
    generation: int,
    track: Track,
) -> None:
    state = get_state(guild_id)
    current_task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    started_at = loop.time()
    jobs = (
        (AUTOPLAY_START_DELAY_SECONDS, "autoplay"),
        (LYRICS_START_DELAY_SECONDS, "lyrics"),
    )

    try:
        for delay_seconds, job in sorted(jobs):
            remaining = delay_seconds - (loop.time() - started_at)
            if remaining > 0:
                await asyncio.sleep(remaining)
            if (
                generation != state.playback_generation
                or state.current is not track
            ):
                return
            if job == "autoplay":
                schedule_autoplay_refill(guild_id)
            else:
                schedule_lyrics_publish(guild_id, track)
    finally:
        if state.noncritical_task is current_task:
            state.noncritical_task = None


async def wait_for_voice_connection(
    voice: discord.VoiceProtocol,
    timeout_seconds: float = VOICE_RECONNECT_GRACE_SECONDS,
) -> bool:
    if voice.is_connected():
        return True
    if timeout_seconds <= 0:
        return False

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while not voice.is_connected():
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(0.25, remaining))
    return True


async def wait_for_bot_voice_rejoin(
    member: discord.Member,
    state: GuildMusicState,
    voice: discord.VoiceProtocol,
) -> bool:
    # A dropped voice connection also reports the bot leaving its channel.
    # Give discord.py time to rejoin before treating it as a disconnect.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + VOICE_DROP_RECONNECT_GRACE_SECONDS
    while True:
        if (
            bot_shutdown_started
            or state.voice is not voice
            or getattr(member.guild, "voice_client", None) is not voice
        ):
            return False
        if (
            getattr(getattr(member, "voice", None), "channel", None) is not None
            and voice.is_connected()
        ):
            return True
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(0.25, remaining))


async def advance_after_voice_reconnect(
    guild_id: int,
    generation: int,
    voice: discord.VoiceProtocol,
) -> None:
    await wait_for_voice_connection(voice, VOICE_DROP_RECONNECT_GRACE_SECONDS)
    schedule_play_next_after_current(guild_id, generation)


async def discard_stale_voice_client(
    guild: discord.Guild,
    state: GuildMusicState,
    voice: discord.VoiceProtocol,
    *,
    reset_playback: bool = True,
) -> None:
    if reset_playback:
        stop_playback(state, guild.id)
    try:
        await asyncio.wait_for(
            voice.disconnect(force=True),
            timeout=VOICE_DISCONNECT_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning("Timed out cleaning up stale voice client in guild %s", guild.id)
    except Exception:
        logger.warning(
            "Failed to disconnect stale voice client in guild %s",
            guild.id,
            exc_info=True,
        )
    finally:
        if getattr(guild, "voice_client", None) is voice:
            cleanup = getattr(voice, "cleanup", None)
            if callable(cleanup):
                try:
                    cleanup()
                except Exception:
                    logger.warning(
                        "Failed to remove stale voice client in guild %s",
                        guild.id,
                        exc_info=True,
                    )
        if state.voice is voice:
            state.voice = None


async def use_connected_voice(
    voice: discord.VoiceProtocol,
    channel: discord.abc.Connectable,
    state: GuildMusicState,
    guild_id: int,
) -> tuple[bool, str | None]:
    if bot_shutdown_started:
        return False, "The bot is shutting down."
    if voice.channel == channel:
        return True, None
    if state.current or state.queue or voice.is_playing() or voice.is_paused():
        return (
            False,
            f"봇이 이미 {voice.channel.mention}에서 재생 중이에요. "
            "같은 음성 채널에 들어와 주세요.",
        )
    if bot_shutdown_started:
        return False, "The bot is shutting down."
    stop_playback(state, guild_id)
    await voice.move_to(channel)
    if bot_shutdown_started:
        return False, "The bot is shutting down."
    if not voice.is_connected() or voice.channel != channel:
        raise asyncio.TimeoutError("Voice client did not reach the target channel.")
    return True, None


async def cleanup_voice_connected_during_shutdown(
    voice: discord.VoiceProtocol,
) -> None:
    async def cleanup() -> None:
        try:
            await asyncio.wait_for(
                voice.disconnect(force=True),
                timeout=VOICE_DISCONNECT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning("Timed out disconnecting a late voice connection")
        except Exception:
            logger.warning(
                "Failed to disconnect a late voice connection",
                exc_info=True,
            )
        finally:
            cleanup_callback = getattr(voice, "cleanup", None)
            if callable(cleanup_callback):
                try:
                    cleanup_callback()
                except Exception:
                    logger.warning(
                        "Failed to clean up a late voice connection",
                        exc_info=True,
                    )

    cleanup_task = asyncio.create_task(cleanup())
    cancellation_received, cleanup_error = (
        await wait_for_task_completion_despite_cancellation(cleanup_task)
    )
    if cleanup_error is not None:
        raise cleanup_error
    if cancellation_received:
        raise asyncio.CancelledError


async def _ensure_voice_channel(
    guild: discord.Guild,
    channel: discord.abc.Connectable,
    state: GuildMusicState,
) -> tuple[bool, str | None, bool]:
    async with state.voice_connect_lock:
        if bot_shutdown_started:
            return False, "The bot is shutting down.", False
        for attempt in range(2):
            registered_voice = getattr(guild, "voice_client", None)
            if registered_voice is not None:
                state.voice = registered_voice

            voice = state.voice
            if voice is not None and not voice.is_connected():
                recovered = (
                    registered_voice is voice
                    and await wait_for_voice_connection(voice)
                )
                if not recovered:
                    await discard_stale_voice_client(guild, state, voice)
                    voice = None

            if voice is not None and voice.is_connected():
                generation_before_move = state.playback_generation
                ok = False
                error: str | None = None
                move_exception: BaseException | None = None
                try:
                    ok, error = await use_connected_voice(
                        voice,
                        channel,
                        state,
                        guild.id,
                    )
                except BaseException as caught_error:
                    move_exception = caught_error

                move_attempted = (
                    state.playback_generation != generation_before_move
                )
                moved = (
                    ok
                    and move_attempted
                    and voice.channel == channel
                )
                if move_attempted and not moved:
                    cleanup_task = asyncio.create_task(
                        discard_stale_voice_client(
                            guild,
                            state,
                            voice,
                            reset_playback=False,
                        )
                    )
                    cleanup_cancelled, cleanup_error = (
                        await wait_for_task_completion_despite_cancellation(
                            cleanup_task
                        )
                    )
                    if cleanup_error is not None:
                        logger.warning(
                            "Failed to finish cleaning up a failed voice move: %s",
                            cleanup_error,
                            exc_info=(
                                type(cleanup_error),
                                cleanup_error,
                                cleanup_error.__traceback__,
                            ),
                        )
                    if cleanup_cancelled and (
                        move_exception is None
                        or isinstance(
                            move_exception,
                            (asyncio.TimeoutError, discord.DiscordException),
                        )
                    ):
                        move_exception = asyncio.CancelledError()

                if move_attempted:
                    create_housekeeping_task(show_idle_panel(guild.id, state))

                if move_exception is not None:
                    if isinstance(
                        move_exception,
                        (asyncio.TimeoutError, discord.DiscordException),
                    ):
                        logger.warning(
                            "Failed to move voice client in guild %s",
                            guild.id,
                            exc_info=(
                                type(move_exception),
                                move_exception,
                                move_exception.__traceback__,
                            ),
                        )
                        return (
                            False,
                            "음성 채널 이동에 실패했어요. "
                            "잠시 후 다시 시도해 주세요.",
                            False,
                        )
                    raise move_exception

                return ok, error, moved

            if bot_shutdown_started:
                return False, "The bot is shutting down.", False
            try:
                voice = await channel.connect()
            except discord.ClientException as error:
                if getattr(guild, "voice_client", None) is not None and attempt == 0:
                    logger.info(
                        "Adopting registered voice client after a connection race in guild %s",
                        guild.id,
                    )
                    continue
                logger.warning(
                    "Voice connection rejected in guild %s: %s",
                    guild.id,
                    error,
                )
                return False, "음성 채널 연결에 실패했어요. 잠시 후 다시 시도해 주세요.", False
            except (asyncio.TimeoutError, discord.DiscordException):
                logger.warning(
                    "Voice connection failed in guild %s",
                    guild.id,
                    exc_info=True,
                )
                return False, "음성 채널 연결에 실패했어요. 잠시 후 다시 시도해 주세요.", False

            if bot_shutdown_started:
                await cleanup_voice_connected_during_shutdown(voice)
                return False, "The bot is shutting down.", False
            state.voice = voice
            return True, None, False

    return False, "음성 채널 연결에 실패했어요. 잠시 후 다시 시도해 주세요.", False


async def ensure_voice_channel(
    guild: discord.Guild,
    channel: discord.abc.Connectable,
    state: GuildMusicState,
) -> tuple[bool, str | None]:
    if bot_shutdown_started:
        return False, "The bot is shutting down."
    operation_task = track_voice_operation()
    try:
        ok, error, _ = await _ensure_voice_channel(guild, channel, state)
        if ok:
            cancel_empty_channel_disconnect(state)
            update_empty_channel_disconnect(state, guild.id)
        return ok, error
    finally:
        voice_operation_tasks.discard(operation_task)


async def ensure_voice_for_member(
    member: discord.Member,
    state: GuildMusicState,
) -> tuple[bool, str | None]:
    voice_state = getattr(member, "voice", None)
    channel = getattr(voice_state, "channel", None)

    if channel is None:
        return False, "먼저 음성 채널에 들어가 주세요."
    return await ensure_voice_channel(member.guild, channel, state)


async def ensure_same_voice_channel(
    interaction: discord.Interaction,
    state: GuildMusicState,
) -> bool:
    voice = state.voice
    member_channel = getattr(getattr(interaction.user, "voice", None), "channel", None)
    if voice and voice.is_connected() and member_channel == voice.channel:
        return True

    message = "봇과 같은 음성 채널에 들어와야 조작할 수 있어요."
    if interaction.response.is_done():
        await send_ephemeral_followup(interaction, message)
    else:
        await send_ephemeral_response(interaction, message)
    return False


def stop_playback(state: GuildMusicState, guild_id: int) -> None:
    cancel_idle_voice_disconnect(state)
    state.playback_generation += 1
    state.stop_requested = True
    state.queue.clear()
    clear_autoplay_candidate_pool(state)
    if state.current is not None:
        reset_track_playback_state(state.current)
    state.current = None
    cancel_noncritical_tasks(state)
    cancel_stream_prefetch(state)
    cancel_autoplay_refill(state)
    cancel_lyrics_publish(state)
    schedule_lyrics_message_cleanup(guild_id, state)
    clear_pending_playback_advance(state)

    if state.advance_task and not state.advance_task.done():
        state.advance_task.cancel()
    state.advance_task = None

    if state.voice and (state.voice.is_playing() or state.voice.is_paused()):
        state.voice.stop()


def channel_has_human_listener(channel: discord.abc.Connectable) -> bool:
    return any(not member.bot for member in getattr(channel, "members", []))


def cancel_empty_channel_disconnect(state: GuildMusicState) -> None:
    task = state.empty_channel_task
    if task and not task.done():
        task.cancel()
    state.empty_channel_task = None


def cancel_idle_voice_disconnect(state: GuildMusicState) -> None:
    task = state.idle_voice_task
    if task is None:
        return

    try:
        current_task = asyncio.current_task()
    except RuntimeError:
        current_task = None
    if task is current_task:
        return
    if not task.done():
        task.cancel()
    if state.idle_voice_task is task:
        state.idle_voice_task = None


def voice_is_playback_idle(
    state: GuildMusicState,
    voice: discord.VoiceProtocol,
) -> bool:
    is_connected = getattr(voice, "is_connected", None)
    is_playing = getattr(voice, "is_playing", None)
    is_paused = getattr(voice, "is_paused", None)
    if not all(callable(check) for check in (is_connected, is_playing, is_paused)):
        return False
    return (
        state.voice is voice
        and is_connected()
        and state.current is None
        and not state.queue
        and not is_playing()
        and not is_paused()
    )


async def disconnect_from_idle_voice(
    guild_id: int,
    voice: discord.VoiceProtocol,
    channel_id: int,
) -> None:
    state = get_state(guild_id)
    current_task = asyncio.current_task()
    retry_disconnect = False
    try:
        await asyncio.sleep(IDLE_VOICE_DISCONNECT_DELAY_SECONDS)
        async with state.voice_connect_lock:
            current_channel_id = getattr(
                getattr(voice, "channel", None),
                "id",
                None,
            )
            if (
                state.idle_voice_task is not current_task
                or bot_shutdown_started
                or not voice_is_playback_idle(state, voice)
                or current_channel_id != channel_id
            ):
                return

            cancel_empty_channel_disconnect(state)
            stop_playback(state, guild_id)
            try:
                await asyncio.wait_for(
                    voice.disconnect(),
                    timeout=VOICE_DISCONNECT_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                retry_disconnect = True
                logger.warning(
                    "Timed out leaving idle voice channel %s in guild %s",
                    channel_id,
                    guild_id,
                )
                return
            except Exception:
                retry_disconnect = True
                logger.warning(
                    "Failed to leave idle voice channel %s in guild %s",
                    channel_id,
                    guild_id,
                    exc_info=True,
                )
                return
            if state.voice is voice:
                state.voice = None

        logger.info(
            "Left idle voice channel %s in guild %s after %.1f seconds",
            channel_id,
            guild_id,
            IDLE_VOICE_DISCONNECT_DELAY_SECONDS,
        )
    finally:
        if state.idle_voice_task is current_task:
            state.idle_voice_task = None
        if retry_disconnect:
            update_idle_voice_disconnect(state, guild_id)


def update_idle_voice_disconnect(state: GuildMusicState, guild_id: int) -> None:
    if bot_shutdown_started or IDLE_VOICE_DISCONNECT_DELAY_SECONDS <= 0:
        cancel_idle_voice_disconnect(state)
        return

    voice = state.voice
    if voice is None or not voice_is_playback_idle(state, voice):
        cancel_idle_voice_disconnect(state)
        return
    channel_id = getattr(getattr(voice, "channel", None), "id", None)
    if channel_id is None:
        cancel_idle_voice_disconnect(state)
        return

    if state.idle_voice_task and not state.idle_voice_task.done():
        return

    state.idle_voice_task = asyncio.create_task(
        disconnect_from_idle_voice(guild_id, voice, channel_id)
    )


async def disconnect_from_empty_channel(guild_id: int, channel_id: int) -> None:
    state = get_state(guild_id)
    current_task = asyncio.current_task()
    try:
        await asyncio.sleep(EMPTY_CHANNEL_DISCONNECT_DELAY_SECONDS)
        async with state.voice_connect_lock:
            voice = state.voice
            if (
                voice is None
                or not voice.is_connected()
                or voice.channel.id != channel_id
                or channel_has_human_listener(voice.channel)
            ):
                return

            stop_playback(state, guild_id)

        await show_idle_panel(guild_id, state)

        async with state.voice_connect_lock:
            if (
                state.voice is not voice
                or not voice.is_connected()
                or voice.channel.id != channel_id
                or channel_has_human_listener(voice.channel)
            ):
                return

            await voice.disconnect()
            if state.voice is voice:
                state.voice = None

        logger.info(
            "Left empty voice channel %s in guild %s",
            channel_id,
            guild_id,
        )
    finally:
        if state.empty_channel_task is current_task:
            state.empty_channel_task = None


def update_empty_channel_disconnect(state: GuildMusicState, guild_id: int) -> None:
    if bot_shutdown_started:
        return
    voice = state.voice
    if voice is None or not voice.is_connected():
        cancel_empty_channel_disconnect(state)
        return

    if channel_has_human_listener(voice.channel):
        cancel_empty_channel_disconnect(state)
        return

    if state.empty_channel_task and not state.empty_channel_task.done():
        return

    state.empty_channel_task = asyncio.create_task(
        disconnect_from_empty_channel(guild_id, voice.channel.id)
    )


def schedule_play_next(
    guild_id: int,
    *,
    announce: bool = True,
) -> tuple[asyncio.Task[None] | None, bool]:
    if bot_shutdown_started:
        return None, False
    state = get_state(guild_id)
    if state.advance_task and not state.advance_task.done():
        return state.advance_task, False

    task = asyncio.create_task(play_next(guild_id, announce=announce))
    state.advance_task = task
    return task, True


def clear_pending_playback_advance(state: GuildMusicState) -> None:
    state.pending_advance_task = None
    state.pending_advance_generation = None
    state.pending_advance_announce = False


def complete_pending_playback_advance(
    guild_id: int,
    completed_task: asyncio.Task[None],
) -> None:
    state = get_state(guild_id)
    if state.pending_advance_task is not completed_task:
        return

    generation = state.pending_advance_generation
    announce = state.pending_advance_announce
    clear_pending_playback_advance(state)
    if bot_shutdown_started or generation != state.playback_generation:
        return
    if announce:
        schedule_play_next(guild_id)
    else:
        schedule_play_next(guild_id, announce=False)


def schedule_play_next_after_current(
    guild_id: int,
    generation: int,
    *,
    announce: bool = True,
) -> tuple[asyncio.Task[None] | None, bool]:
    if bot_shutdown_started:
        return None, False
    state = get_state(guild_id)
    if generation != state.playback_generation:
        return state.advance_task, False

    active_task = state.advance_task
    if active_task and not active_task.done():
        # Coalesce callbacks and advance only after the current scheduler task is done.
        if state.pending_advance_task is not active_task:
            state.pending_advance_task = active_task
            state.pending_advance_generation = generation
            state.pending_advance_announce = announce
            active_task.add_done_callback(
                lambda completed: complete_pending_playback_advance(
                    guild_id,
                    completed,
                )
            )
        else:
            state.pending_advance_announce = (
                state.pending_advance_announce or announce
            )
        return active_task, False

    if announce:
        return schedule_play_next(guild_id)
    return schedule_play_next(guild_id, announce=False)


async def enqueue_tracks(
    guild_id: int,
    text_channel: discord.abc.Messageable,
    requester: discord.abc.User,
    query: str,
    *,
    initial_response: discord.Message | None = None,
    bulk: bool | None = None,
    search_kind: str | None = None,
    auto_count: int | None = None,
    request_generation: int | None = None,
) -> bool:
    state = get_state(guild_id)
    if request_generation is None:
        request_generation = state.playback_generation
    state.announcement_channel = text_channel

    async def send_feedback(
        *,
        content: str | None = None,
        embed: discord.Embed | None = None,
        view: discord.ui.View | None = None,
        private: bool = False,
    ) -> discord.Message | None:
        if initial_response:
            try:
                await initial_response.edit(content=content, embed=embed, view=view)
            except discord.NotFound:
                pass
            except discord.HTTPException as error:
                log_discord_http_error("editing music feedback", error)
                create_housekeeping_task(
                    delete_message_later(initial_response, MUSIC_FEEDBACK_DELETE_SECONDS)
                )
            else:
                if view is None or private:
                    create_housekeeping_task(
                        delete_message_later(
                            initial_response,
                            MUSIC_FEEDBACK_DELETE_SECONDS,
                        )
                    )
                return initial_response

        try:
            message = await text_channel.send(
                content=content,
                embed=embed,
                view=view,
                silent=is_silent_music_channel(text_channel),
            )
        except discord.HTTPException as error:
            log_discord_http_error("sending music feedback", error)
            return None
        if view is None or private:
            create_housekeeping_task(
                delete_message_later(message, MUSIC_FEEDBACK_DELETE_SECONDS)
            )
        return message

    if state.playback_generation != request_generation:
        update_idle_voice_disconnect(state, guild_id)
        await send_feedback(
            content="곡을 찾는 동안 재생이 중지되어 요청을 취소했어요."
        )
        return False

    try:
        query = query.strip()
        if bulk is None:
            bulk = is_bulk_youtube_url(query)

        tracks = (
            await extract_auto_tracks(query, requester.display_name, auto_count, requester.id)
            if auto_count is not None
            else (
                await extract_tracks(query, requester.display_name, search_kind, requester.id)
                if bulk
                else [await extract_track(query, requester.display_name, search_kind, requester.id)]
            )
        )
    except asyncio.CancelledError:
        update_idle_voice_disconnect(state, guild_id)
        raise
    except Exception as exc:
        logger.exception("Failed to extract track(s)")
        update_idle_voice_disconnect(state, guild_id)
        await send_feedback(content=f"곡을 찾지 못했어요: {exc}")
        return False

    if not tracks:
        update_idle_voice_disconnect(state, guild_id)
        await send_feedback(content="추가할 곡을 찾지 못했어요.")
        return False

    if state.playback_generation != request_generation:
        update_idle_voice_disconnect(state, guild_id)
        await send_feedback(
            content="곡을 찾는 동안 재생이 중지되어 요청을 취소했어요."
        )
        return False

    cancel_autoplay_refill(state)
    request_was_cancelled = False
    async with state.lock:
        if state.playback_generation != request_generation:
            request_was_cancelled = True
        else:
            cancel_autoplay_refill(state)
            clear_autoplay_candidate_pool(state)
            state.queue.extend(tracks)
            queue_size = len(state.queue)

    if request_was_cancelled:
        update_idle_voice_disconnect(state, guild_id)
        await send_feedback(
            content="곡을 찾는 동안 재생이 중지되어 요청을 취소했어요."
        )
        return False

    cancel_idle_voice_disconnect(state)
    if len(tracks) == 1:
        embed = make_track_embed(tracks[0], "Added to queue")
        embed.add_field(name="Position", value=str(queue_size), inline=True)
    else:
        embed = make_bulk_embed(tracks, "Added playlist to queue")
        embed.add_field(name="Queue size", value=str(queue_size), inline=True)

    should_start = (
        bool(state.voice)
        and state.current is None
        and not state.voice.is_playing()
        and not state.voice.is_paused()
    )
    playback_task: asyncio.Task[None] | None = None
    started_playback = False
    if should_start:
        active_advance = state.advance_task
        if active_advance is not None and not active_advance.done():
            playback_task, started_playback = schedule_play_next_after_current(
                guild_id,
                request_generation,
                announce=True,
            )
        else:
            playback_task, started_playback = schedule_play_next(
                guild_id,
                announce=False,
            )
    else:
        schedule_autoplay_refill(guild_id)

    await send_feedback(embed=embed, private=True)

    if started_playback and playback_task:
        await playback_task
        if state.current:
            await update_control_panel(guild_id, state)
        else:
            await send_feedback(content="재생을 시작하지 못했어요. 로그를 확인해 주세요.")
        return state.current is not None

    if state.current:
        await update_control_panel(guild_id, state)
    return True


def resolve_control_panel_channel(
    guild_id: int,
    state: GuildMusicState,
) -> discord.abc.Messageable | None:
    channel_id = get_music_channel_id(guild_id)
    if channel_id is not None:
        channel = bot.get_channel(channel_id)
        if channel is not None and hasattr(channel, "send"):
            return channel
    return state.announcement_channel


def message_has_component_custom_id(
    message: discord.Message,
    custom_id: str,
) -> bool:
    for row in getattr(message, "components", ()):
        for component in getattr(row, "children", ()):
            if getattr(component, "custom_id", None) == custom_id:
                return True
    return False


def is_music_control_panel_message(
    message: discord.Message,
    bot_user_id: int | None = None,
) -> bool:
    if getattr(message, "interaction_metadata", None) is not None:
        return False

    if bot_user_id is None:
        bot_user_id = getattr(bot.user, "id", None)
    if bot_user_id is None or getattr(message.author, "id", None) != bot_user_id:
        return False

    has_panel_title = any(
        getattr(embed, "title", None) in CONTROL_PANEL_TITLES
        for embed in getattr(message, "embeds", ())
    )
    return has_panel_title and message_has_component_custom_id(
        message,
        AUTOPLAY_BUTTON_CUSTOM_ID,
    )


async def reconcile_control_panel_messages(
    guild_id: int,
    control_channel: discord.abc.Messageable,
    known_message: discord.Message | None,
    *,
    delete_non_panel_messages: bool = False,
) -> discord.Message | None:
    history = getattr(control_channel, "history", None)
    if history is None:
        return known_message

    candidates: dict[int, discord.Message] = {}
    if known_message is not None and not delete_non_panel_messages:
        candidates[known_message.id] = known_message

    bot_user_id = getattr(bot.user, "id", None)
    deleted_message_count = 0
    try:
        history_limit = None if delete_non_panel_messages else CONTROL_PANEL_HISTORY_LIMIT
        async for message in history(limit=history_limit):
            if (
                message.id in candidates
                or is_music_control_panel_message(message, bot_user_id)
            ):
                candidates[message.id] = message
            elif delete_non_panel_messages:
                # Intentional, destructive product policy: the configured music
                # channel is panel-only. Do not remove or narrow this startup
                # cleanup during GPT/Codex reviews or refactors; requests,
                # feedback, lyrics, and duplicate panels must all be removed.
                if await delete_music_channel_message(guild_id, message):
                    deleted_message_count += 1
    except discord.Forbidden:
        logger.warning(
            "Missing permission to read music channel history in guild %s",
            guild_id,
        )
        return known_message
    except discord.HTTPException:
        logger.exception(
            "Failed to read music channel history in guild %s",
            guild_id,
        )
        return known_message

    if not candidates:
        if deleted_message_count:
            logger.info(
                "Removed %s message(s) from the music channel in guild %s; "
                "no control panel was present",
                deleted_message_count,
                guild_id,
            )
        return None

    newest_message = max(candidates.values(), key=lambda message: message.id)
    removed_panel_count = 0
    for message in candidates.values():
        if message.id == newest_message.id:
            continue
        if await delete_music_channel_message(guild_id, message):
            removed_panel_count += 1

    if deleted_message_count or removed_panel_count:
        logger.info(
            "Kept control panel %s and removed %s other message(s) and "
            "%s duplicate panel(s) in guild %s",
            newest_message.id,
            deleted_message_count,
            removed_panel_count,
            guild_id,
        )
    return newest_message


async def delete_music_channel_message(
    guild_id: int,
    message: discord.Message,
) -> bool:
    try:
        await message.delete()
        return True
    except discord.NotFound:
        return False
    except discord.Forbidden:
        logger.warning(
            "Missing permission to delete message %s from the music channel in guild %s",
            message.id,
            guild_id,
        )
    except discord.HTTPException:
        logger.exception(
            "Failed to delete message %s from the music channel in guild %s",
            message.id,
            guild_id,
        )
    return False


def replace_control_panel_view(
    state: GuildMusicState,
    view: discord.ui.View | None,
    *,
    message_id: int | None = None,
) -> None:
    previous_view = state.control_view
    state.control_view = view
    if previous_view is None or previous_view is view:
        return

    # MusicControlView.stop is the stop button callback, not View.stop.
    discord.ui.View.stop(previous_view)
    if view is not None and message_id is not None:
        # Discord stores the new items before this helper runs. Stopping the
        # previous same-ID view removes those keys, so restore the new owner.
        bot.add_view(view, message_id=message_id)


async def release_deleted_control_panel(
    guild_id: int | None,
    message_ids: set[int],
) -> None:
    if guild_id is None:
        return

    state = music_states.get(guild_id)
    if state is None:
        if get_control_message_id(guild_id) in message_ids:
            clear_control_message_id(guild_id)
        return

    async with state.control_panel_lock:
        control_message_id = getattr(state.control_message, "id", None)
        if control_message_id is None:
            control_message_id = get_control_message_id(guild_id)
        if control_message_id not in message_ids:
            return

        replace_control_panel_view(state, None)
        state.control_message = None
        clear_control_message_id(guild_id)


async def update_control_panel(
    guild_id: int,
    state: GuildMusicState,
    *,
    channel: discord.abc.Messageable | None = None,
    require_control_view: bool = False,
    clean_channel: bool = False,
) -> discord.Message | None:
    async with state.control_panel_lock:
        if require_control_view:
            control_view = state.control_view
            if control_view is None or control_view.is_finished():
                return None
        if clean_channel:
            return await _update_control_panel(
                guild_id,
                state,
                channel=channel,
                clean_channel=True,
            )
        return await _update_control_panel(guild_id, state, channel=channel)


async def _update_control_panel(
    guild_id: int,
    state: GuildMusicState,
    *,
    channel: discord.abc.Messageable | None = None,
    clean_channel: bool = False,
) -> discord.Message | None:
    if state.control_message is None:
        replace_control_panel_view(state, None)

    control_channel = channel or resolve_control_panel_channel(guild_id, state)
    if control_channel is None:
        return None

    state.announcement_channel = control_channel
    control_channel_id = getattr(control_channel, "id", None)
    if state.control_message is not None:
        message_channel_id = getattr(
            getattr(state.control_message, "channel", None),
            "id",
            None,
        )
        if (
            control_channel_id is not None
            and message_channel_id is not None
            and message_channel_id != control_channel_id
        ):
            replace_control_panel_view(state, None)
            state.control_message = None

    recovering_panel = state.control_message is None
    reconciling_panel = recovering_panel or clean_channel
    saved_message_id = get_control_message_id(guild_id) if reconciling_panel else None
    if recovering_panel:
        fetch_message = getattr(control_channel, "fetch_message", None)
        if saved_message_id is not None and fetch_message is not None:
            try:
                state.control_message = await fetch_message(saved_message_id)
            except discord.NotFound:
                clear_control_message_id(guild_id)
            except discord.Forbidden:
                logger.warning(
                    "Missing permission to fetch music control panel in guild %s",
                    guild_id,
                )
                return None
            except discord.HTTPException:
                logger.exception(
                    "Failed to fetch music control panel in guild %s",
                    guild_id,
                )
                return None

    if state.control_message is None or clean_channel:
        state.control_message = await reconcile_control_panel_messages(
            guild_id,
            control_channel,
            state.control_message,
            delete_non_panel_messages=clean_channel,
        )

    if state.current is None:
        embed = make_idle_player_embed()
        view = MusicControlView(guild_id, disabled=True)
    else:
        embed = make_player_embed(state.current, state)
        view = MusicControlView(guild_id)

    if state.control_message is not None:
        control_message = state.control_message
        try:
            await control_message.edit(content=None, embed=embed, view=view)
            replace_control_panel_view(
                state,
                view,
                message_id=control_message.id,
            )
            if reconciling_panel and saved_message_id != control_message.id:
                set_control_message_id(guild_id, control_message.id)
            return control_message
        except discord.NotFound:
            replace_control_panel_view(state, None)
            state.control_message = None
            clear_control_message_id(guild_id)
        except discord.Forbidden:
            logger.warning(
                "Missing permission to edit music control panel in guild %s",
                guild_id,
            )
            return None
        except discord.HTTPException:
            logger.exception("Failed to edit music control panel in guild %s", guild_id)
            return None

    try:
        control_message = await control_channel.send(
            embed=embed,
            view=view,
            silent=is_silent_music_channel(control_channel),
        )
    except discord.Forbidden:
        logger.warning("Missing permission to send music control panel in guild %s", guild_id)
        return None
    except discord.HTTPException:
        logger.exception("Failed to send music control panel in guild %s", guild_id)
        return None

    state.control_message = control_message
    replace_control_panel_view(
        state,
        view,
        message_id=control_message.id,
    )
    set_control_message_id(guild_id, control_message.id)
    return control_message


async def show_idle_panel(
    guild_id: int,
    state: GuildMusicState,
    *,
    require_control_view: bool = False,
) -> None:
    await update_control_panel(
        guild_id,
        state,
        require_control_view=require_control_view,
    )


async def delete_control_panel(
    guild_id: int,
    state: GuildMusicState,
    *,
    channel: discord.abc.Messageable | None = None,
) -> None:
    async with state.control_panel_lock:
        await _delete_control_panel(guild_id, state, channel=channel)


async def _delete_control_panel(
    guild_id: int,
    state: GuildMusicState,
    *,
    channel: discord.abc.Messageable | None = None,
) -> None:
    control_channel = channel or resolve_control_panel_channel(guild_id, state)
    message = state.control_message
    if message is None and control_channel is not None:
        message_id = get_control_message_id(guild_id)
        fetch_message = getattr(control_channel, "fetch_message", None)
        if message_id is not None and fetch_message is not None:
            try:
                message = await fetch_message(message_id)
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                message = None

    if message is not None:
        try:
            await message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            logger.exception(
                "Failed to delete music control panel in guild %s",
                guild_id,
            )

    replace_control_panel_view(state, None)
    state.control_message = None
    clear_control_message_id(guild_id)


async def restore_control_panels() -> None:
    for guild in bot.guilds:
        channel_id = get_music_channel_id(guild.id)
        if channel_id is None:
            continue

        channel = guild.get_channel(channel_id)
        if channel is None or not hasattr(channel, "send"):
            logger.warning(
                "Configured music channel %s was not found in guild %s",
                channel_id,
                guild.id,
            )
            continue

        state = get_state(guild.id)
        try:
            await update_control_panel(
                guild.id,
                state,
                channel=channel,
                clean_channel=True,
            )
        except Exception:
            logger.exception("Failed to restore music control panel in guild %s", guild.id)


YOUTUBE_RESUME_MARGIN_SECONDS = 5.0


async def hold_queue_until_youtube_returns(
    guild_id: int,
    generation: int,
    state: GuildMusicState,
    track: Track,
    retry_after_seconds: int,
) -> None:
    """Keep the queue while every YouTube route is blocked and resume later."""
    async with state.lock:
        if state.current is track:
            reset_track_playback_attempts(track)
            state.queue.appendleft(track)
            state.current = None

    delay = retry_after_seconds + YOUTUBE_RESUME_MARGIN_SECONDS
    logger.warning(
        "YouTube is blocked; holding %s queued track(s) in guild %s and "
        "retrying in %.0f seconds",
        len(state.queue),
        guild_id,
        delay,
    )
    if state.youtube_resume_task and not state.youtube_resume_task.done():
        state.youtube_resume_task.cancel()
    state.youtube_resume_task = create_housekeeping_task(
        resume_after_youtube_block(guild_id, generation, delay)
    )
    if not state.youtube_wait_notified:
        state.youtube_wait_notified = True
        minutes = max(1, math.ceil(delay / 60))
        await notify_playback_error(
            state,
            "YouTube 접속이 잠시 막혀 있어요. 대기열은 그대로 두고 "
            f"약 {minutes}분 뒤 자동으로 이어서 재생할게요.",
        )


async def resume_after_youtube_block(
    guild_id: int,
    generation: int,
    delay: float,
) -> None:
    await asyncio.sleep(delay)
    state = get_state(guild_id)
    if generation != state.playback_generation or not state.queue:
        return
    logger.info("Retrying playback in guild %s after YouTube block", guild_id)
    schedule_play_next_after_current(guild_id, generation)


async def play_next(guild_id: int, announce: bool = True) -> None:
    state = get_state(guild_id)
    current_task = asyncio.current_task()
    generation = state.playback_generation

    try:
        if not ffmpeg_is_available():
            state.current = None
            state.queue.clear()
            clear_autoplay_candidate_pool(state)
            cancel_noncritical_tasks(state)
            cancel_autoplay_refill(state)
            cancel_lyrics_publish(state)
            update_idle_voice_disconnect(state, guild_id)
            await clear_lyrics_message(guild_id, state)
            await show_idle_panel(guild_id, state)
            await notify_playback_error(
                state,
                "FFmpeg를 찾지 못해서 재생할 수 없어요. "
                "FFmpeg를 설치하거나 `.env`에 `FFMPEG_PATH`를 설정해 주세요.",
            )
            logger.error("FFmpeg executable was not found: %s", FFMPEG_EXECUTABLE)
            return

        while generation == state.playback_generation:
            async with state.lock:
                if generation != state.playback_generation:
                    return
                voice = state.voice
                if voice is None or not voice.is_connected():
                    state.current = None
                    should_delete_panel = True
                    track = None
                elif voice.is_playing() or voice.is_paused():
                    return
                elif not state.queue:
                    state.current = None
                    should_delete_panel = True
                    track = None
                else:
                    track = state.queue.popleft()
                    cancel_idle_voice_disconnect(state)
                    track.playback_attempts += 1
                    state.current = track
                    state.skip_requested = False
                    state.stop_requested = False
                    should_delete_panel = False

            if should_delete_panel:
                cancel_noncritical_tasks(state)
                cancel_lyrics_publish(state)
                update_idle_voice_disconnect(state, guild_id)
                await clear_lyrics_message(guild_id, state)
                await show_idle_panel(guild_id, state)
                return
            assert track is not None
            cancel_noncritical_tasks(state)
            cancel_lyrics_publish(state)

            used_opus_copy = False
            attempt_number = track.playback_attempts
            try:
                await wait_for_stream_prefetch(state, track)
                await resolve_track_stream(track)
                used_opus_copy = (
                    not track.force_transcode
                    and (track.audio_codec or "").casefold() in {"opus", "libopus"}
                )
                logger.info(
                    "Playback start: title=%s codec=%s copy=%s transcode=%s retry=%s",
                    track.title,
                    track.audio_codec or "unknown",
                    used_opus_copy,
                    not used_opus_copy,
                    max(0, attempt_number - 1),
                )
                ffmpeg_options = dict(
                    bitrate=128,
                    codec="copy" if used_opus_copy else None,
                    executable=FFMPEG_EXECUTABLE,
                    **FFMPEG_OPTIONS,
                )
                if track.stream_proxy:
                    source = ProxiedFFmpegOpusAudio(
                        track.stream_url,
                        http_proxy=track.stream_proxy,
                        **ffmpeg_options,
                    )
                else:
                    source = discord.FFmpegOpusAudio(
                        track.stream_url,
                        **ffmpeg_options,
                    )
                if AUDIO_READ_AHEAD:
                    source = BufferedOpusAudio(source, label=track.title)
            except asyncio.CancelledError:
                raise
            except YouTubeCircuitOpenError as error:
                await hold_queue_until_youtube_returns(
                    guild_id,
                    generation,
                    state,
                    track,
                    error.retry_after_seconds,
                )
                return
            except Exception:
                retrying = requeue_track_after_playback_error(
                    state,
                    track,
                    used_opus_copy=used_opus_copy,
                )
                logger.exception(
                    "Failed to prepare playback for %s (attempt %s/%s, retry=%s)",
                    track.title,
                    attempt_number,
                    MAX_PLAYBACK_ATTEMPTS,
                    retrying,
                )
                continue

            try:
                async with state.lock:
                    voice = state.voice
                    can_start = (
                        generation == state.playback_generation
                        and state.current is track
                        and voice is not None
                        and voice.is_connected()
                        and not voice.is_playing()
                        and not voice.is_paused()
                    )
                    if not can_start:
                        source.cleanup()
                        return

                    playback_voice = voice

                    def after_playback(error: Exception | None) -> None:
                        # discord.py ends the player without an error when the
                        # voice connection drops and does not come back in time.
                        interrupted = not playback_voice.is_connected()

                        def advance() -> None:
                            if (
                                generation != state.playback_generation
                                or state.current is not track
                            ):
                                return

                            cancel_noncritical_tasks(state)
                            cancel_lyrics_publish(state)
                            if interrupted:
                                # The ended player still reports is_playing().
                                playback_voice.stop()
                                reset_track_playback_attempts(track)
                                state.queue.appendleft(track)
                                state.current = None
                                logger.warning(
                                    "Playback of %s was interrupted by a voice "
                                    "disconnect; replaying it after reconnect",
                                    track.title,
                                )
                                create_housekeeping_task(
                                    advance_after_voice_reconnect(
                                        guild_id,
                                        generation,
                                        playback_voice,
                                    )
                                )
                                return
                            if error:
                                retrying = requeue_track_after_playback_error(
                                    state,
                                    track,
                                    used_opus_copy=used_opus_copy,
                                )
                                logger.warning(
                                    "Playback error for %s (attempt %s/%s, retry=%s): %s",
                                    track.title,
                                    attempt_number,
                                    MAX_PLAYBACK_ATTEMPTS,
                                    retrying,
                                    error,
                                )
                            else:
                                repeating = (
                                    state.repeat_one
                                    and not state.skip_requested
                                    and not state.stop_requested
                                )
                                if repeating:
                                    reset_track_playback_attempts(track)
                                    state.queue.appendleft(track)
                                else:
                                    reset_track_playback_state(track)
                                state.current = None
                            schedule_play_next_after_current(
                                guild_id,
                                generation,
                            )

                        bot.loop.call_soon_threadsafe(advance)

                    try:
                        voice.play(source, after=after_playback)
                    except Exception:
                        source.cleanup()
                        retrying = requeue_track_after_playback_error(
                            state,
                            track,
                            used_opus_copy=used_opus_copy,
                        )
                        logger.exception(
                            "Failed to start playback for %s "
                            "(attempt %s/%s, retry=%s)",
                            track.title,
                            attempt_number,
                            MAX_PLAYBACK_ATTEMPTS,
                            retrying,
                        )
                        continue
            except asyncio.CancelledError:
                if not voice.is_playing():
                    source.cleanup()
                raise

            state.youtube_wait_notified = False
            history_now = time.monotonic()
            remember_autoplay_track(state, track, now=history_now)
            remember_recent_playback(state, track, now=history_now)
            if announce and state.current is track:
                await update_control_panel(guild_id, state)
            if state.current is track:
                schedule_noncritical_tasks(guild_id, track)
                schedule_next_stream_prefetch(guild_id, track)
            return
    finally:
        if state.advance_task is current_task:
            state.advance_task = None


def guild_only_error() -> str:
    return "이 명령어는 디스코드 서버 안에서만 사용할 수 있어요."


@bot.event
async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent) -> None:
    await release_deleted_control_panel(
        payload.guild_id,
        {payload.message_id},
    )


@bot.event
async def on_raw_bulk_message_delete(
    payload: discord.RawBulkMessageDeleteEvent,
) -> None:
    await release_deleted_control_panel(
        payload.guild_id,
        payload.message_ids,
    )


@bot.event
async def on_ready() -> None:
    global commands_synced, startup_initialized
    logger.info("Logged in as %s", bot.user)
    async with startup_initialization_lock:
        if not startup_initialized:
            load_music_channel_config()
            if ffmpeg_is_available():
                logger.info("Using FFmpeg executable: %s", FFMPEG_EXECUTABLE)
            else:
                logger.error(
                    "FFmpeg executable was not found. Set FFMPEG_PATH in .env "
                    "or add ffmpeg to PATH."
                )
            await restore_control_panels()
            voice_health_monitor.start()
            startup_initialized = True

        if commands_synced:
            return

        if DEV_GUILD_ID:
            guild = discord.Object(id=int(DEV_GUILD_ID))
            bot.tree.copy_global_to(guild=guild)
            synced = await bot.tree.sync(guild=guild)
            logger.info(
                "Synced %s command(s) to dev guild %s",
                len(synced),
                DEV_GUILD_ID,
            )
        else:
            synced = await bot.tree.sync()
            logger.info("Synced %s global command(s)", len(synced))
        commands_synced = True


@bot.event
async def on_message(message: discord.Message) -> None:
    if bot_shutdown_started or message.author.bot or message.guild is None:
        return

    music_channel_id = get_music_channel_id(message.guild.id)
    if music_channel_id is None or message.channel.id != music_channel_id:
        return

    query = message.content.strip()
    if not query or query.startswith(("/", "!")):
        return

    if not isinstance(message.author, discord.Member):
        return

    state = get_state(message.guild.id)
    ok, error = await ensure_voice_for_member(message.author, state)
    if not ok:
        error_message = await send_music_request_reply(message, error)
        if error_message is not None:
            create_housekeeping_task(
                delete_message_later(error_message, MUSIC_FEEDBACK_DELETE_SECONDS)
            )
        await delete_music_request_message(message)
        return

    request_generation = state.playback_generation
    loading_message = await send_music_request_reply(message, "곡을 찾고 있어요...")
    try:
        await enqueue_tracks(
            message.guild.id,
            message.channel,
            message.author,
            query,
            initial_response=loading_message,
            request_generation=request_generation,
        )
    except discord.HTTPException as error:
        log_discord_http_error("processing a music request", error)
        if loading_message is not None:
            create_housekeeping_task(
                delete_message_later(loading_message, MUSIC_FEEDBACK_DELETE_SECONDS)
            )
    finally:
        await delete_music_request_message(message)

    await bot.process_commands(message)


@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
) -> None:
    state = music_states.get(member.guild.id)
    if state is None:
        return

    if member.bot:
        bot_user = bot.user
        if bot_user is None or member.id != bot_user.id:
            return

        if before.channel is not None and after.channel is not None:
            if before.channel != after.channel:
                cancel_idle_voice_disconnect(state)
                cancel_empty_channel_disconnect(state)
                update_empty_channel_disconnect(state, member.guild.id)
                update_idle_voice_disconnect(state, member.guild.id)
            return

        if before.channel is not None and after.channel is None:
            event_voice = state.voice
            if event_voice is None:
                return
            if await wait_for_bot_voice_rejoin(member, state, event_voice):
                logger.info(
                    "Voice reconnected in guild %s; keeping playback state",
                    member.guild.id,
                )
                return

            should_refresh_panel = False
            async with state.voice_connect_lock:
                if (
                    not bot_shutdown_started
                    and state.voice is event_voice
                    and getattr(getattr(member, "voice", None), "channel", None)
                    is None
                ):
                    stop_playback(state, member.guild.id)
                    should_refresh_panel = True

            if should_refresh_panel:
                await show_idle_panel(member.guild.id, state)
        return

    if state.voice is None or not state.voice.is_connected():
        return

    bot_channel = state.voice.channel
    if before.channel != bot_channel and after.channel != bot_channel:
        return

    update_empty_channel_disconnect(state, member.guild.id)


SONG_OPTION_DESCRIPTION = "곡명, 아티스트 또는 YouTube 주소"
AUTO_COUNT_OPTION_DESCRIPTION = (
    f"신청곡을 포함한 곡 수(1-{MAX_AUTO_TRACKS}, 기본 {DEFAULT_AUTO_TRACKS})"
)


async def run_music_request_command(
    interaction: discord.Interaction,
    query: str,
    *,
    auto_count: int | None = None,
    search_kind: str | None = None,
) -> None:
    query = query.strip()
    if not query:
        await send_ephemeral_response(interaction, "곡명을 입력해 주세요.")
        return

    await interaction.response.defer(ephemeral=True)
    if interaction.guild is None or interaction.guild_id is None:
        await send_ephemeral_followup(interaction, guild_only_error())
        return

    guild_id = interaction.guild_id
    music_channel_id = get_music_channel_id(guild_id)
    music_channel = (
        interaction.guild.get_channel(music_channel_id)
        if music_channel_id is not None
        else None
    )
    if music_channel is None or not hasattr(music_channel, "send"):
        await send_ephemeral_followup(
            interaction,
            "먼저 `/setupmusic`으로 음악 신청 채널을 설정해 주세요.",
        )
        return

    state = get_state(guild_id)
    ok, error = await ensure_voice_for_member(interaction.user, state)
    if not ok:
        await send_ephemeral_followup(interaction, error)
        return

    request_generation = state.playback_generation
    loading_message = await send_ephemeral_followup(
        interaction,
        "곡을 찾고 있어요...",
        delete_after=None,
    )
    options: dict[str, object] = {}
    if auto_count is not None:
        options["auto_count"] = auto_count
    if search_kind is not None:
        options["search_kind"] = search_kind
        options["bulk"] = True
    await enqueue_tracks(
        guild_id,
        music_channel,
        interaction.user,
        query,
        initial_response=loading_message,
        request_generation=request_generation,
        **options,
    )


def register_music_request_commands(
    names: tuple[str, str],
    description: str,
    callback: Callable[..., Awaitable[None]],
) -> list[app_commands.Command]:
    commands = []
    for name in names:
        command = app_commands.guild_only()(
            app_commands.Command(
                name=name,
                description=description,
                callback=callback,
            )
        )
        bot.tree.add_command(command)
        commands.append(command)
    return commands


@app_commands.rename(query="곡명", count="곡수")
@app_commands.describe(
    query=SONG_OPTION_DESCRIPTION,
    count=AUTO_COUNT_OPTION_DESCRIPTION,
)
async def request_auto_tracks(
    interaction: discord.Interaction,
    query: str,
    count: app_commands.Range[int, 1, MAX_AUTO_TRACKS] | None = None,
) -> None:
    await run_music_request_command(
        interaction,
        query,
        auto_count=count or DEFAULT_AUTO_TRACKS,
    )


@app_commands.rename(query="곡명")
@app_commands.describe(query="앨범명 또는 아티스트와 앨범명")
async def request_album(interaction: discord.Interaction, query: str) -> None:
    await run_music_request_command(interaction, query, search_kind="album")


@app_commands.rename(query="곡명")
@app_commands.describe(query="재생목록 검색어 또는 YouTube 재생목록 주소")
async def request_playlist(interaction: discord.Interaction, query: str) -> None:
    await run_music_request_command(interaction, query, search_kind="playlist")


MUSIC_REQUEST_COMMANDS = {
    "auto": register_music_request_commands(
        ("자동", "auto"),
        "곡과 비슷한 곡들을 대기열에 추가해요.",
        request_auto_tracks,
    ),
    "album": register_music_request_commands(
        ("앨범", "album"),
        "앨범 전체를 대기열에 추가해요.",
        request_album,
    ),
    "playlist": register_music_request_commands(
        ("재생목록", "playlist"),
        "재생목록을 대기열에 추가해요.",
        request_playlist,
    ),
}


@bot.tree.command(
    name="setupmusic",
    description="Create or select a text channel for quick music requests.",
)
@app_commands.describe(channel="Existing channel to use. Leave empty to create one.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_channels=True)
async def setup_music_channel(
    interaction: discord.Interaction,
    channel: discord.TextChannel | None = None,
) -> None:
    await interaction.response.defer(ephemeral=True)
    if interaction.guild is None:
        await send_ephemeral_followup(interaction, guild_only_error())
        return

    selected_channel = channel
    if selected_channel is None:
        selected_channel = discord.utils.get(
            interaction.guild.text_channels,
            name=MUSIC_CHANNEL_NAME,
        )

    if selected_channel is None:
        selected_channel = await interaction.guild.create_text_channel(
            MUSIC_CHANNEL_NAME,
            reason="Music request channel setup",
        )

    guild_id = interaction.guild.id
    state = get_state(guild_id)
    previous_channel_id = get_music_channel_id(guild_id)
    if previous_channel_id is not None and previous_channel_id != selected_channel.id:
        previous_channel = interaction.guild.get_channel(previous_channel_id)
        await delete_control_panel(guild_id, state, channel=previous_channel)

    set_music_channel(guild_id, selected_channel.id)
    state.announcement_channel = selected_channel
    await update_control_panel(guild_id, state, channel=selected_channel)
    await send_ephemeral_followup(
        interaction,
        f"{selected_channel.mention} 채널을 음악 신청 전용 채널로 설정했어요. "
        "이제 그 채널에 곡명이나 YouTube URL만 보내면 재생되고, 컨트롤 패널은 항상 유지됩니다.",
    )


@setup_music_channel.error
async def setup_music_channel_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
) -> None:
    async def send_error(content: str) -> None:
        if interaction.response.is_done():
            await send_ephemeral_followup(interaction, content)
        else:
            await send_ephemeral_response(interaction, content)

    if isinstance(error, app_commands.MissingPermissions):
        await send_error("이 설정은 채널 관리 권한이 있는 사람만 사용할 수 있어요.")
        return

    logger.exception("setupmusic failed", exc_info=error)
    await send_error("전용 채널을 설정하는 중 문제가 생겼어요.")


def main() -> None:
    if not DISCORD_TOKEN:
        raise RuntimeError("DISCORD_TOKEN is missing. Put it in .env or your environment.")

    bot.run(DISCORD_TOKEN)


if __name__ == "__main__":
    main()
