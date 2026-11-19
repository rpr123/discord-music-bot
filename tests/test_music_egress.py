import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import bot
import music_egress
import music_extraction
import music_ytdl
from music_egress import EgressRoute, YouTubeEgress
from music_models import STREAM_PROXY_INFO_KEY
from music_track_metadata import make_track_from_info

BLOCK_ERROR = "ERROR: [youtube] abc: Sign in to confirm you're not a bot."


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeEgress(YouTubeEgress):
    """Egress whose proxy routes start instantly and never spawn processes."""

    def __init__(self, route_names: list[str], **kwargs) -> None:
        routes = [
            EgressRoute(name, f"http://127.0.0.1:{25345 + index}", Path(f"{name}.conf"))
            for index, name in enumerate(route_names)
        ]
        super().__init__(routes, **kwargs)
        self.starts: list[str] = []
        self.running: set[str] = set()
        self.start_results: dict[str, bool] = {}

    def _is_running(self, route: EgressRoute) -> bool:
        return route.name in self.running

    async def _start(self, route: EgressRoute) -> bool:
        self.starts.append(route.name)
        started = self.start_results.get(route.name, True)
        if started:
            self.running.add(route.name)
        return started

    async def _stop(self, route: EgressRoute) -> None:
        self.running.discard(route.name)


class WireproxyConfigTests(unittest.TestCase):
    def test_reads_http_bind_address(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "warp6.conf"
            path.write_text(
                "WGConfig = ./wgcf-profile.conf\n\n"
                "[Socks5]\nBindAddress = 127.0.0.1:1080\n\n"
                "[http]\nBindAddress = 127.0.0.1:25345 # comment\n",
                encoding="utf-8",
            )
            self.assertEqual(
                music_egress.read_wireproxy_http_proxy(path),
                "http://127.0.0.1:25345",
            )

    def test_missing_http_section_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "warp.conf"
            path.write_text("[Socks5]\nBindAddress = 127.0.0.1:1080\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                music_egress.read_wireproxy_http_proxy(path)

    def test_stamp_stream_proxy_marks_entries(self) -> None:
        info = {"entries": [{"id": "a"}, None, {"id": "b"}]}
        music_egress.stamp_stream_proxy(info, "http://proxy")
        self.assertEqual(info[STREAM_PROXY_INFO_KEY], "http://proxy")
        self.assertEqual(info["entries"][0][STREAM_PROXY_INFO_KEY], "http://proxy")
        self.assertEqual(info["entries"][2][STREAM_PROXY_INFO_KEY], "http://proxy")

    def test_with_proxy_leaves_direct_options_untouched(self) -> None:
        options = {"format": "bestaudio"}
        self.assertIs(music_egress.with_proxy(options, None), options)
        self.assertEqual(
            music_egress.with_proxy(options, "http://proxy"),
            {"format": "bestaudio", "proxy": "http://proxy"},
        )
        self.assertNotIn("proxy", options)


class FallbackRunTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        music_ytdl.youtube_circuit_open_until = 0.0
        music_ytdl.youtube_circuit_reason = None
        self.clock = FakeClock()

    async def asyncTearDown(self) -> None:
        music_ytdl.youtube_circuit_open_until = 0.0
        music_ytdl.youtube_circuit_reason = None

    async def run_with(self, egress: YouTubeEgress, worker: AsyncMock) -> dict:
        loop = asyncio.get_running_loop()
        with (
            patch.object(music_ytdl, "youtube_egress", egress),
            patch.object(music_ytdl, "run_ytdl_worker", worker),
        ):
            return await music_ytdl.run_ytdl_worker_with_fallback(
                {"format": "bestaudio"},
                "https://www.youtube.com/watch?v=abc",
                loop.time() + 30,
                label="audio stream resolve",
                job_kind="playback_stream",
                priority="0",
                queue_wait_seconds=0.0,
            )

    @staticmethod
    def proxies_used(worker: AsyncMock) -> list[str | None]:
        return [call.args[0].get("proxy") for call in worker.await_args_list]

    async def test_direct_block_moves_request_to_first_fallback(self) -> None:
        egress = FakeEgress(["warp6", "warp4"], clock=self.clock, block_seconds=1800)
        worker = AsyncMock(side_effect=[RuntimeError(BLOCK_ERROR), {"id": "abc"}])

        info = await self.run_with(egress, worker)

        self.assertEqual(self.proxies_used(worker), [None, "http://127.0.0.1:25345"])
        self.assertEqual(info[STREAM_PROXY_INFO_KEY], "http://127.0.0.1:25345")
        self.assertEqual(egress.routes[0].blocked_until, self.clock.now + 1800)
        self.assertEqual(music_ytdl.get_youtube_circuit_retry_after(), 0)
        self.assertEqual(
            worker.await_args_list[1].kwargs["label"],
            "audio stream resolve via warp6",
        )

    async def test_blocked_direct_route_is_skipped_until_it_expires(self) -> None:
        egress = FakeEgress(["warp6"], clock=self.clock, block_seconds=1800)
        egress.routes[0].blocked_until = self.clock.now + 60
        worker = AsyncMock(return_value={"id": "abc"})

        await self.run_with(egress, worker)
        self.assertEqual(self.proxies_used(worker), ["http://127.0.0.1:25345"])

        self.clock.now += 61
        await self.run_with(egress, worker)
        self.assertEqual(self.proxies_used(worker)[-1], None)

    async def test_blocked_fallback_reconnects_before_moving_on(self) -> None:
        egress = FakeEgress(
            ["warp6", "warp4"],
            clock=self.clock,
            block_seconds=1800,
            max_reconnects=2,
        )
        egress.routes[0].blocked_until = self.clock.now + 600
        worker = AsyncMock(
            side_effect=[
                RuntimeError(BLOCK_ERROR),
                RuntimeError(BLOCK_ERROR),
                RuntimeError(BLOCK_ERROR),
                {"id": "abc"},
            ]
        )

        info = await self.run_with(egress, worker)

        self.assertEqual(
            self.proxies_used(worker),
            [
                "http://127.0.0.1:25345",
                "http://127.0.0.1:25345",
                "http://127.0.0.1:25345",
                "http://127.0.0.1:25346",
            ],
        )
        self.assertEqual(egress.starts, ["warp6", "warp6", "warp6", "warp4"])
        self.assertEqual(egress.routes[1].blocked_until, self.clock.now + 1800)
        self.assertEqual(egress.routes[1].reconnects, 0)
        self.assertEqual(info[STREAM_PROXY_INFO_KEY], "http://127.0.0.1:25346")

    async def test_success_resets_reconnect_count(self) -> None:
        egress = FakeEgress(["warp6"], clock=self.clock, max_reconnects=2)
        egress.routes[0].blocked_until = self.clock.now + 600
        worker = AsyncMock(side_effect=[RuntimeError(BLOCK_ERROR), {"id": "abc"}])

        await self.run_with(egress, worker)

        self.assertEqual(egress.routes[1].reconnects, 0)
        self.assertEqual(egress.routes[1].blocked_until, 0.0)

    async def test_all_routes_blocked_opens_circuit_until_first_route_returns(self) -> None:
        egress = FakeEgress(
            ["warp6"],
            clock=self.clock,
            block_seconds=1800,
            max_reconnects=0,
        )
        egress.routes[0].blocked_until = self.clock.now + 300
        worker = AsyncMock(side_effect=RuntimeError(BLOCK_ERROR))

        with self.assertRaisesRegex(RuntimeError, "Sign in to confirm"):
            await self.run_with(egress, worker)

        retry_after = music_ytdl.get_youtube_circuit_retry_after()
        self.assertGreater(retry_after, 290)
        self.assertLessEqual(retry_after, 300)
        with self.assertRaises(music_ytdl.YouTubeCircuitOpenError):
            await self.run_with(egress, worker)

    async def test_route_that_cannot_start_is_skipped(self) -> None:
        egress = FakeEgress(["warp6", "warp4"], clock=self.clock, block_seconds=1800)
        egress.routes[0].blocked_until = self.clock.now + 600
        egress.start_results["warp6"] = False
        worker = AsyncMock(return_value={"id": "abc"})

        await self.run_with(egress, worker)

        self.assertEqual(self.proxies_used(worker), ["http://127.0.0.1:25346"])
        self.assertEqual(egress.routes[1].blocked_until, self.clock.now + 1800)

    async def test_without_fallback_block_errors_behave_as_before(self) -> None:
        egress = YouTubeEgress([], clock=self.clock)
        worker = AsyncMock(side_effect=RuntimeError(BLOCK_ERROR))

        with self.assertRaisesRegex(RuntimeError, "Sign in to confirm"):
            await self.run_with(egress, worker)

        self.assertEqual(egress.routes[0].blocked_until, 0.0)
        self.assertEqual(worker.await_count, 1)

    async def test_non_block_errors_do_not_switch_routes(self) -> None:
        egress = FakeEgress(["warp6"], clock=self.clock)
        worker = AsyncMock(side_effect=RuntimeError("Video unavailable"))

        with self.assertRaisesRegex(RuntimeError, "Video unavailable"):
            await self.run_with(egress, worker)

        self.assertEqual(self.proxies_used(worker), [None])
        self.assertEqual(egress.routes[0].blocked_until, 0.0)


class StreamProxyTrackTests(unittest.IsolatedAsyncioTestCase):
    def test_track_keeps_proxy_only_with_stream_url(self) -> None:
        info = {
            "title": "Song",
            "webpage_url": "https://www.youtube.com/watch?v=abc",
            "url": "https://rr1---sn.googlevideo.com/videoplayback?ip=1",
            "formats": [{"format_id": "251"}],
            STREAM_PROXY_INFO_KEY: "http://proxy",
        }
        self.assertEqual(
            make_track_from_info(info, "tester", "abc").stream_proxy,
            "http://proxy",
        )

    async def test_resolve_track_stream_records_route(self) -> None:
        track = bot.Track(
            title="Song",
            webpage_url="https://www.youtube.com/watch?v=abc",
            requester="tester",
            source_url="https://www.youtube.com/watch?v=abc",
        )
        info = {
            "title": "Song",
            "url": "https://rr1---sn.googlevideo.com/videoplayback?ip=1",
            "formats": [{"format_id": "251"}],
            "acodec": "opus",
            STREAM_PROXY_INFO_KEY: "http://proxy",
        }
        with patch.object(
            music_extraction,
            "extract_ytdl_info",
            new=AsyncMock(return_value=info),
        ):
            await music_extraction.resolve_track_stream(track)

        self.assertEqual(track.stream_proxy, "http://proxy")
        music_extraction.invalidate_track_stream(track)
        self.assertIsNone(track.stream_proxy)


class ProxiedFFmpegTests(unittest.TestCase):
    def test_ffmpeg_gets_http_proxy_environment(self) -> None:
        with patch.object(subprocess, "Popen") as popen:
            music_egress.ProxiedFFmpegOpusAudio(
                "https://rr1---sn.googlevideo.com/videoplayback",
                http_proxy="http://127.0.0.1:25345",
                codec="copy",
                executable="ffmpeg",
            )

        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["http_proxy"], "http://127.0.0.1:25345")
        self.assertEqual(popen.call_args.args[0][0], "ffmpeg")


class HoldQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_track_stays_queued_and_notifies_once(self) -> None:
        state = bot.GuildMusicState()
        track = bot.Track(
            title="Song",
            webpage_url="https://www.youtube.com/watch?v=abc",
            requester="tester",
            source_url="https://www.youtube.com/watch?v=abc",
        )
        track.playback_attempts = 1
        state.current = track
        created: list = []

        def capture_task(coroutine):
            coroutine.close()
            created.append(coroutine)
            return None

        with (
            patch.object(bot, "create_housekeeping_task", side_effect=capture_task),
            patch.object(bot, "notify_playback_error", new=AsyncMock()) as notify,
        ):
            await bot.hold_queue_until_youtube_returns(1, 0, state, track, 120)
            self.assertIsNone(state.current)
            self.assertEqual(list(state.queue), [track])
            self.assertEqual(track.playback_attempts, 0)

            state.current = state.queue.popleft()
            await bot.hold_queue_until_youtube_returns(1, 0, state, track, 120)

        self.assertEqual(notify.await_count, 1)
        self.assertIn("3분", notify.await_args.args[1])
        self.assertEqual(len(created), 2)
        self.assertEqual(list(state.queue), [track])

    async def test_resume_skips_stale_generation(self) -> None:
        state = bot.GuildMusicState()
        state.queue.append(object())
        state.playback_generation = 2
        with (
            patch.object(bot, "get_state", return_value=state),
            patch.object(bot, "schedule_play_next_after_current") as schedule,
        ):
            await bot.resume_after_youtube_block(1, 1, 0)
            schedule.assert_not_called()
            await bot.resume_after_youtube_block(1, 2, 0)
            schedule.assert_called_once_with(1, 2)


if __name__ == "__main__":
    unittest.main()
