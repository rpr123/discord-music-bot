"""Voice connection diagnostics written to ``logs/voice-health.jsonl``.

Two kinds of records help tell why playback cut out:

* ``voice_drop``: written when discord.py reports that the voice websocket
  dropped. It carries the close code, how long the reconnect took, whether the
  endpoint changed, whether the main gateway reconnected around the same time,
  ping results to the voice server and to a host outside Discord, unresolved
  incidents on Discord's status page, the last periodic sample and a ``hint``.
* ``voice_sample``: written every ``VOICE_HEALTH_SAMPLE_SECONDS`` while audio is
  playing, so short stutters that never reconnect can be matched against path
  loss, voice heartbeat latency, late send-thread frames and server load.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from logging.handlers import RotatingFileHandler
from typing import Any, Callable, Iterable

import aiohttp
import discord

from music_config import (
    DISCORD_STATUS_INCIDENTS_URL,
    VOICE_HEALTH_LOG_BACKUP_COUNT,
    VOICE_HEALTH_LOG_ENABLED,
    VOICE_HEALTH_LOG_FILE,
    VOICE_HEALTH_LOG_MAX_BYTES,
    VOICE_HEALTH_PROBE_COUNT,
    VOICE_HEALTH_PROBE_HOST,
    VOICE_HEALTH_SAMPLE_SECONDS,
    logger,
)


# How long a drop record waits for the reconnect before it is written anyway.
DROP_RECONNECT_WAIT_SECONDS = 30.0
# A main gateway reconnect this close to a voice drop counts as simultaneous.
GATEWAY_EVENT_WINDOW_SECONDS = 60.0
# Packet loss at or above this percentage is treated as a lossy path.
LOSSY_PATH_PERCENT = 20.0
PING_INTERVAL_SECONDS = 0.2
PING_REPLY_TIMEOUT_SECONDS = 1
STATUS_REQUEST_TIMEOUT_SECONDS = 5.0

_PING_PACKETS = re.compile(r"(\d+) packets transmitted, (\d+) (?:packets )?received")
_PING_RTT = re.compile(r"= ([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+) ms")


def local_timestamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def finite_ms(seconds: float | None) -> int | None:
    if seconds is None or not math.isfinite(seconds):
        return None
    return round(seconds * 1000)


# --------------------------------------------------------------------------
# JSONL writer
# --------------------------------------------------------------------------

_handler: RotatingFileHandler | None = None
_write_failed = False


def write_voice_health_event(event: str, **details: object) -> None:
    """Append one record; diagnostics must never break playback."""
    global _handler, _write_failed
    if not VOICE_HEALTH_LOG_ENABLED:
        return
    try:
        message = json.dumps(
            {
                "schema_version": 1,
                "timestamp": local_timestamp(),
                "event": event,
                **details,
            },
            ensure_ascii=False,
        )
        if _handler is None:
            VOICE_HEALTH_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            _handler = RotatingFileHandler(
                VOICE_HEALTH_LOG_FILE,
                maxBytes=VOICE_HEALTH_LOG_MAX_BYTES,
                backupCount=VOICE_HEALTH_LOG_BACKUP_COUNT,
                encoding="utf-8",
                delay=True,
            )
            _handler.setFormatter(logging.Formatter("%(message)s"))
        _handler.handle(logging.LogRecord(
            "voice-health", logging.INFO, __file__, 0, message, (), None,
        ))
    except (OSError, ValueError, TypeError):
        if not _write_failed:
            logger.warning("Could not write voice health diagnostics", exc_info=True)
            _write_failed = True


# --------------------------------------------------------------------------
# Probes
# --------------------------------------------------------------------------


def parse_ping_output(host: str, output: str) -> dict[str, Any]:
    result: dict[str, Any] = {"host": host}
    packets = _PING_PACKETS.search(output)
    if packets is None:
        result["error"] = (output.strip().splitlines() or ["no ping summary"])[-1][:200]
        return result
    sent, received = int(packets.group(1)), int(packets.group(2))
    result["sent"] = sent
    result["received"] = received
    result["loss_percent"] = round(100.0 * (sent - received) / sent, 1) if sent else None
    rtt = _PING_RTT.search(output)
    if rtt is not None:
        result["rtt_avg_ms"] = float(rtt.group(2))
        result["rtt_max_ms"] = float(rtt.group(3))
        result["rtt_mdev_ms"] = float(rtt.group(4))
    return result


async def ping_host(host: str, count: int = VOICE_HEALTH_PROBE_COUNT) -> dict[str, Any]:
    """Ping ``host`` with the system ping; ICMP may be filtered by the target."""
    try:
        process = await asyncio.create_subprocess_exec(
            "ping",
            "-n",
            "-q",
            "-c",
            str(count),
            "-i",
            str(PING_INTERVAL_SECONDS),
            "-W",
            str(PING_REPLY_TIMEOUT_SECONDS),
            host,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    except OSError as error:
        return {"host": host, "error": f"ping unavailable: {error}"[:200]}
    try:
        output, _ = await process.communicate()
    except asyncio.CancelledError:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    return parse_ping_output(host, output.decode("utf-8", "replace"))


def parse_unresolved_incidents(payload: dict[str, Any]) -> list[dict[str, Any]]:
    incidents = []
    for incident in payload.get("incidents") or []:
        incidents.append({
            "name": str(incident.get("name") or "")[:200],
            "impact": incident.get("impact"),
            "status": incident.get("status"),
            "started_at": incident.get("started_at") or incident.get("created_at"),
            "components": [
                str(component.get("name"))
                for component in incident.get("components") or []
                if component.get("name")
            ],
        })
    return incidents


async def fetch_discord_incidents() -> dict[str, Any]:
    """Unresolved incidents on Discord's public status page."""
    try:
        timeout = aiohttp.ClientTimeout(total=STATUS_REQUEST_TIMEOUT_SECONDS)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(DISCORD_STATUS_INCIDENTS_URL) as response:
                response.raise_for_status()
                payload = await response.json(content_type=None)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        return {"error": f"{type(error).__name__}: {error}"[:200]}
    return {"incidents": parse_unresolved_incidents(payload)}


# --------------------------------------------------------------------------
# Server load
# --------------------------------------------------------------------------


def parse_proc_stat_cpu(text: str) -> tuple[int, ...] | None:
    for line in text.splitlines():
        if line.startswith("cpu "):
            return tuple(int(value) for value in line.split()[1:])
    return None


def cpu_percentages(
    previous: tuple[int, ...] | None,
    current: tuple[int, ...] | None,
) -> dict[str, float]:
    if previous is None or current is None or len(previous) != len(current):
        return {}
    deltas = [max(0, after - before) for before, after in zip(previous, current)]
    total = sum(deltas)
    if total <= 0:
        return {}
    # /proc/stat: user nice system idle iowait irq softirq steal ...
    idle = deltas[3] + (deltas[4] if len(deltas) > 4 else 0)
    steal = deltas[7] if len(deltas) > 7 else 0
    iowait = deltas[4] if len(deltas) > 4 else 0
    return {
        "busy_percent": round(100.0 * (total - idle) / total, 1),
        "iowait_percent": round(100.0 * iowait / total, 1),
        "steal_percent": round(100.0 * steal / total, 1),
    }


def read_proc_stat_cpu() -> tuple[int, ...] | None:
    try:
        with open("/proc/stat", encoding="ascii") as stat_file:
            return parse_proc_stat_cpu(stat_file.read())
    except OSError:
        return None


def read_mem_available_mb() -> int | None:
    try:
        with open("/proc/meminfo", encoding="ascii") as meminfo:
            for line in meminfo:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def read_load_1m() -> float | None:
    try:
        return round(os.getloadavg()[0], 2)
    except (OSError, AttributeError):
        return None


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------


def probe_loss(probe: dict[str, Any] | None) -> float | None:
    if not probe:
        return None
    loss = probe.get("loss_percent")
    return float(loss) if isinstance(loss, (int, float)) else None


def classify_drop(
    *,
    incidents: dict[str, Any] | None,
    gateway_reconnected: bool,
    neutral_probe: dict[str, Any] | None,
    voice_probe: dict[str, Any] | None,
    voice_probe_baseline: dict[str, Any] | None,
) -> str:
    """A best guess for the drop's cause; the raw fields stay in the record."""
    if incidents and incidents.get("incidents"):
        return "discord_incident"
    if gateway_reconnected:
        return "bot_network"
    neutral_loss = probe_loss(neutral_probe)
    if neutral_loss is not None and neutral_loss >= LOSSY_PATH_PERCENT:
        return "network_path"
    voice_loss = probe_loss(voice_probe)
    baseline_loss = probe_loss(voice_probe_baseline)
    # A voice server that never answers ping says nothing about this drop.
    voice_ip_answers_ping = baseline_loss is not None and baseline_loss < 100.0
    if (
        voice_ip_answers_ping
        and voice_loss is not None
        and voice_loss >= LOSSY_PATH_PERCENT
    ):
        return "discord_voice_server"
    return "unknown"


# --------------------------------------------------------------------------
# Monitor
# --------------------------------------------------------------------------


def voice_endpoint_ip(voice: Any) -> str | None:
    connection = getattr(voice, "_connection", None)
    endpoint_ip = getattr(connection, "endpoint_ip", None)
    return endpoint_ip if isinstance(endpoint_ip, str) and endpoint_ip else None


@dataclass
class PendingDrop:
    started_at: float
    timestamp: str
    message: str
    close_code: int | None
    endpoint_before: str | None
    voice_ip: str | None
    last_sample: dict[str, Any] | None
    attempts: int = 1
    reconnected_at: float | None = None
    endpoint_after: str | None = None
    reconnected: asyncio.Event = field(default_factory=asyncio.Event)


class _DiscordLogHandler(logging.Handler):
    def __init__(self, monitor: "VoiceHealthMonitor") -> None:
        super().__init__(level=logging.INFO)
        self.monitor = monitor

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.monitor.handle_discord_log(record)
        except Exception:
            self.handleError(record)


class VoiceHealthMonitor:
    """Watches discord.py's voice logs and samples the voice path while playing."""

    def __init__(
        self,
        voices: Callable[[], Iterable[tuple[int, Any]]],
        *,
        clock: Callable[[], float] = time.monotonic,
        write: Callable[..., None] = write_voice_health_event,
    ) -> None:
        self._voices = voices
        self._clock = clock
        self._write = write
        self._log_handler: _DiscordLogHandler | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._sampler_task: asyncio.Task[None] | None = None
        self._drop_tasks: set[asyncio.Task[None]] = set()
        self._pending_drop: PendingDrop | None = None
        self._endpoint: str | None = None
        self._voice_ip: str | None = None
        self._gateway_events: list[float] = []
        self._last_sample: dict[str, Any] | None = None
        self._cpu_times = read_proc_stat_cpu()

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        if not VOICE_HEALTH_LOG_ENABLED:
            return
        loop = asyncio.get_running_loop()
        if self._loop is loop:
            return
        # A previous event loop ended without stop(); drop what it left behind.
        self._detach()
        self._loop = loop
        self._log_handler = _DiscordLogHandler(self)
        logging.getLogger("discord").addHandler(self._log_handler)
        if VOICE_HEALTH_SAMPLE_SECONDS > 0:
            self._sampler_task = asyncio.create_task(self._sample_forever())

    async def stop(self) -> None:
        loop = self._loop
        tasks = self._detach()
        if tasks and loop is asyncio.get_running_loop():
            await asyncio.gather(*tasks, return_exceptions=True)

    def _detach(self) -> list[asyncio.Task[None]]:
        """Remove the log hook and cancel tasks; returns tasks of a live loop."""
        if self._log_handler is not None:
            logging.getLogger("discord").removeHandler(self._log_handler)
            self._log_handler = None
        tasks = [task for task in (self._sampler_task, *self._drop_tasks) if task]
        self._sampler_task = None
        self._drop_tasks.clear()
        self._pending_drop = None
        loop, self._loop = self._loop, None
        if loop is None or loop.is_closed():
            return []
        for task in tasks:
            task.cancel()
        return tasks

    # -- discord.py log events ---------------------------------------------

    def handle_discord_log(self, record: logging.LogRecord) -> None:
        template = record.msg if isinstance(record.msg, str) else ""
        if record.name == "discord.voice_state":
            if template.startswith("Voice handshake complete. Endpoint found"):
                self._endpoint = str(record.args[0]) if record.args else None
                if self._pending_drop is not None:
                    self._pending_drop.endpoint_after = self._endpoint
            elif template.startswith(("Voice connection complete", "Successfully resumed")):
                self._call_in_loop(self._on_voice_connected)
            elif template.startswith("Disconnected from voice"):
                self._call_in_loop(self._on_voice_dropped, record)
            return
        if record.name in {"discord.gateway", "discord.client"} and (
            "RESUMED session" in template
            or "Attempting a reconnect" in template
            or "has connected to Gateway" in template
        ):
            now = self._clock()
            self._gateway_events = [
                event
                for event in self._gateway_events
                if now - event <= GATEWAY_EVENT_WINDOW_SECONDS * 2
            ]
            self._gateway_events.append(now)

    def _call_in_loop(self, callback: Callable[..., None], *args: Any) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            callback(*args)
        else:
            loop.call_soon_threadsafe(callback, *args)

    def _on_voice_dropped(self, record: logging.LogRecord) -> None:
        pending = self._pending_drop
        if pending is not None and pending.reconnected_at is None:
            pending.attempts += 1
            return
        close_code = None
        if record.exc_info and isinstance(record.exc_info[1], discord.ConnectionClosed):
            close_code = record.exc_info[1].code
        elif "close code" in record.msg and record.args:
            close_code = record.args[0] if isinstance(record.args[0], int) else None
        self._refresh_voice_ip()
        pending = PendingDrop(
            started_at=self._clock(),
            timestamp=local_timestamp(),
            message=record.getMessage()[:200],
            close_code=close_code,
            endpoint_before=self._endpoint,
            voice_ip=self._voice_ip,
            last_sample=self._last_sample,
        )
        self._pending_drop = pending
        task = asyncio.create_task(self._record_drop(pending))
        self._drop_tasks.add(task)
        task.add_done_callback(self._drop_tasks.discard)

    def _on_voice_connected(self) -> None:
        self._refresh_voice_ip()
        pending = self._pending_drop
        if pending is not None and pending.reconnected_at is None:
            pending.reconnected_at = self._clock()
            pending.endpoint_after = self._endpoint
            pending.reconnected.set()

    def _refresh_voice_ip(self) -> None:
        for _, voice in self._voices():
            endpoint_ip = voice_endpoint_ip(voice)
            if endpoint_ip:
                self._voice_ip = endpoint_ip
                return

    async def _record_drop(self, pending: PendingDrop) -> None:
        reconnect_wait = asyncio.create_task(pending.reconnected.wait())
        try:
            # Probe right away; the path state matters most near the drop.
            neutral_probe, voice_probe, incidents = await asyncio.gather(
                self._probe_neutral(),
                self._probe_voice(pending.voice_ip),
                fetch_discord_incidents(),
            )
            remaining = DROP_RECONNECT_WAIT_SECONDS - (self._clock() - pending.started_at)
            if remaining > 0:
                await asyncio.wait({reconnect_wait}, timeout=remaining)

            gateway_reconnected = any(
                abs(event - pending.started_at) <= GATEWAY_EVENT_WINDOW_SECONDS
                for event in self._gateway_events
            )
            baseline = (pending.last_sample or {}).get("voice_probe")
            reconnect_seconds = (
                round(pending.reconnected_at - pending.started_at, 2)
                if pending.reconnected_at is not None
                else None
            )
            self._write(
                "voice_drop",
                dropped_at=pending.timestamp,
                close_code=pending.close_code,
                message=pending.message,
                attempts=pending.attempts,
                reconnected=pending.reconnected_at is not None,
                reconnect_seconds=reconnect_seconds,
                endpoint_before=pending.endpoint_before,
                endpoint_after=pending.endpoint_after,
                endpoint_changed=(
                    pending.endpoint_after is not None
                    and pending.endpoint_after != pending.endpoint_before
                ),
                gateway_reconnected_nearby=gateway_reconnected,
                neutral_probe=neutral_probe,
                voice_probe=voice_probe,
                discord_status=incidents,
                system=self._system_snapshot(),
                last_sample=pending.last_sample,
                hint=classify_drop(
                    incidents=incidents,
                    gateway_reconnected=gateway_reconnected,
                    neutral_probe=neutral_probe,
                    voice_probe=voice_probe,
                    voice_probe_baseline=baseline,
                ),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Could not record a voice drop", exc_info=True)
        finally:
            reconnect_wait.cancel()
            if self._pending_drop is pending:
                self._pending_drop = None

    # -- periodic samples ---------------------------------------------------

    async def _probe_neutral(self) -> dict[str, Any] | None:
        if not VOICE_HEALTH_PROBE_HOST:
            return None
        return await ping_host(VOICE_HEALTH_PROBE_HOST)

    async def _probe_voice(self, voice_ip: str | None) -> dict[str, Any] | None:
        if not voice_ip:
            return None
        return await ping_host(voice_ip)

    def _system_snapshot(self) -> dict[str, Any]:
        cpu_times = read_proc_stat_cpu()
        snapshot: dict[str, Any] = cpu_percentages(self._cpu_times, cpu_times)
        self._cpu_times = cpu_times
        snapshot["load_1m"] = read_load_1m()
        snapshot["mem_available_mb"] = read_mem_available_mb()
        return snapshot

    async def _sample_forever(self) -> None:
        while True:
            await asyncio.sleep(VOICE_HEALTH_SAMPLE_SECONDS)
            try:
                await self.sample_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Could not sample voice health", exc_info=True)

    async def sample_once(self) -> None:
        for guild_id, voice in list(self._voices()):
            if not voice.is_connected() or not voice.is_playing():
                continue
            voice_ip = voice_endpoint_ip(voice)
            if voice_ip:
                self._voice_ip = voice_ip
            neutral_probe, voice_probe = await asyncio.gather(
                self._probe_neutral(),
                self._probe_voice(voice_ip),
            )
            source = getattr(voice, "source", None)
            take_stats = getattr(source, "take_timing_stats", None)
            sample = {
                "guild_id": guild_id,
                "endpoint": self._endpoint,
                "voice_latency_ms": finite_ms(voice.latency),
                "voice_average_latency_ms": finite_ms(voice.average_latency),
                "gateway_latency_ms": finite_ms(getattr(voice.client, "latency", None)),
                "neutral_probe": neutral_probe,
                "voice_probe": voice_probe,
                "send_timing": take_stats() if callable(take_stats) else None,
                "system": self._system_snapshot(),
            }
            self._last_sample = {"timestamp": local_timestamp(), **sample}
            self._write("voice_sample", **sample)
