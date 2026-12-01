import asyncio
import logging
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import music_voice_diagnostics as diagnostics


PING_OK = """PING 10.0.0.1 (10.0.0.1) 56(84) bytes of data.

--- 10.0.0.1 ping statistics ---
10 packets transmitted, 9 received, 10% packet loss, time 1813ms
rtt min/avg/max/mdev = 122.209/122.418/131.707/0.915 ms
"""

PING_ALL_LOST = """PING 10.0.0.2 (10.0.0.2) 56(84) bytes of data.

--- 10.0.0.2 ping statistics ---
10 packets transmitted, 0 received, 100% packet loss, time 1840ms
"""


def make_record(
    name: str,
    message: str,
    *args: object,
    exc: BaseException | None = None,
) -> logging.LogRecord:
    exc_info = (type(exc), exc, None) if exc is not None else None
    return logging.LogRecord(name, logging.INFO, __file__, 0, message, args, exc_info)


def connection_closed(code: int) -> discord.ConnectionClosed:
    socket = MagicMock()
    socket.close_code = code
    return discord.ConnectionClosed(socket, shard_id=None, code=code)


class PingParsingTests(unittest.TestCase):
    def test_summary_with_rtt(self) -> None:
        result = diagnostics.parse_ping_output("10.0.0.1", PING_OK)

        self.assertEqual(result["sent"], 10)
        self.assertEqual(result["received"], 9)
        self.assertEqual(result["loss_percent"], 10.0)
        self.assertEqual(result["rtt_avg_ms"], 122.418)
        self.assertEqual(result["rtt_max_ms"], 131.707)

    def test_all_packets_lost_has_no_rtt(self) -> None:
        result = diagnostics.parse_ping_output("10.0.0.2", PING_ALL_LOST)

        self.assertEqual(result["loss_percent"], 100.0)
        self.assertNotIn("rtt_avg_ms", result)

    def test_unparseable_output_keeps_the_last_line(self) -> None:
        result = diagnostics.parse_ping_output("bad", "ping: bad: Name or service not known\n")

        self.assertEqual(result, {"host": "bad", "error": "ping: bad: Name or service not known"})


class StatusAndLoadTests(unittest.TestCase):
    def test_incident_fields_are_kept_short(self) -> None:
        incidents = diagnostics.parse_unresolved_incidents({
            "incidents": [{
                "name": "Issues establishing voice calls",
                "impact": "major",
                "status": "investigating",
                "created_at": "2026-10-31T08:26:00Z",
                "components": [{"name": "Voice"}, {}],
            }]
        })

        self.assertEqual(incidents, [{
            "name": "Issues establishing voice calls",
            "impact": "major",
            "status": "investigating",
            "started_at": "2026-10-31T08:26:00Z",
            "components": ["Voice"],
        }])

    def test_cpu_percentages_include_steal(self) -> None:
        before = diagnostics.parse_proc_stat_cpu("cpu  100 0 100 700 50 0 0 50 0 0\n")
        after = diagnostics.parse_proc_stat_cpu("cpu  200 0 200 1300 100 0 0 200 0 0\n")

        self.assertEqual(
            diagnostics.cpu_percentages(before, after),
            {"busy_percent": 35.0, "iowait_percent": 5.0, "steal_percent": 15.0},
        )
        self.assertEqual(diagnostics.cpu_percentages(None, after), {})


class ClassifyDropTests(unittest.TestCase):
    def classify(self, **overrides) -> str:
        values = {
            "incidents": {"incidents": []},
            "gateway_reconnected": False,
            "neutral_probe": {"loss_percent": 0.0},
            "voice_probe": {"loss_percent": 0.0},
            "voice_probe_baseline": {"loss_percent": 0.0},
        }
        values.update(overrides)
        return diagnostics.classify_drop(**values)

    def test_discord_incident_wins(self) -> None:
        self.assertEqual(
            self.classify(
                incidents={"incidents": [{"name": "voice"}]},
                neutral_probe={"loss_percent": 50.0},
            ),
            "discord_incident",
        )

    def test_main_gateway_reconnect_points_at_the_bot_network(self) -> None:
        self.assertEqual(self.classify(gateway_reconnected=True), "bot_network")

    def test_lossy_neutral_host_points_at_the_path(self) -> None:
        self.assertEqual(
            self.classify(neutral_probe={"loss_percent": 30.0}),
            "network_path",
        )

    def test_voice_server_loss_needs_a_pingable_baseline(self) -> None:
        self.assertEqual(
            self.classify(voice_probe={"loss_percent": 60.0}),
            "discord_voice_server",
        )
        self.assertEqual(
            self.classify(
                voice_probe={"loss_percent": 100.0},
                voice_probe_baseline={"loss_percent": 100.0},
            ),
            "unknown",
        )

    def test_outage_in_continuous_pings_counts_as_lossy(self) -> None:
        self.assertEqual(
            self.classify(neutral_path={"longest_outage_seconds": 2.5}),
            "network_path",
        )
        self.assertEqual(
            self.classify(voice_path={"longest_outage_seconds": 1.0}),
            "discord_voice_server",
        )
        self.assertEqual(
            self.classify(neutral_path={"longest_outage_seconds": 0.5}),
            "unknown",
        )

    def test_clean_probes_are_unknown(self) -> None:
        self.assertEqual(self.classify(), "unknown")
        self.assertEqual(
            self.classify(incidents={"error": "timeout"}, neutral_probe=None),
            "unknown",
        )


class FakeVoice:
    def __init__(self, endpoint_ip: str = "10.0.0.9") -> None:
        self._connection = MagicMock(endpoint_ip=endpoint_ip)
        self.client = MagicMock(latency=0.05)
        self.latency = 0.012
        self.average_latency = float("inf")
        self.playing = True
        self.source = MagicMock()
        self.source.take_timing_stats.return_value = {"late_frames": 2}

    def is_connected(self) -> bool:
        return True

    def is_playing(self) -> bool:
        return self.playing


class FakeWatcher:
    def __init__(self, host: str) -> None:
        self.host = host
        self.started = False
        self.stopped = False
        self._task = None
        self.window = {"host": host, "sent": 120, "lost": 0, "longest_outage_seconds": 0.0}

    def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    def peek_window(self) -> dict:
        return dict(self.window)

    def take_window(self) -> dict:
        return dict(self.window)


class VoiceHealthMonitorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.now = 1000.0
        self.voice = FakeVoice()
        self.events: list[tuple[str, dict]] = []
        self.watchers: list[FakeWatcher] = []

        def make_watcher(host: str) -> FakeWatcher:
            watcher = FakeWatcher(host)
            self.watchers.append(watcher)
            return watcher

        self.monitor = diagnostics.VoiceHealthMonitor(
            lambda: [(42, self.voice)],
            clock=lambda: self.now,
            write=lambda event, **details: self.events.append((event, details)),
            watcher_factory=make_watcher,
        )

    async def asyncSetUp(self) -> None:
        self.monitor._loop = asyncio.get_running_loop()
        self.ping = AsyncMock(side_effect=lambda host: {"host": host, "loss_percent": 0.0})
        self.status = AsyncMock(return_value={"incidents": []})
        self.patches = [
            patch.object(diagnostics, "ping_host", new=self.ping),
            patch.object(diagnostics, "fetch_discord_incidents", new=self.status),
            patch.object(diagnostics, "VOICE_HEALTH_PROBE_HOST", "10.0.0.1"),
            patch.object(diagnostics, "VOICE_HEALTH_SAMPLE_SECONDS", 60.0),
        ]
        for active in self.patches:
            active.start()

    async def asyncTearDown(self) -> None:
        await self.monitor.stop()
        for active in reversed(self.patches):
            active.stop()

    def log(self, name: str, message: str, *args: object, exc=None) -> None:
        self.monitor.handle_discord_log(make_record(name, message, *args, exc=exc))

    async def finish_drops(self) -> None:
        if self.monitor._drop_tasks:
            await asyncio.gather(*list(self.monitor._drop_tasks))

    async def test_drop_and_reconnect_are_recorded_together(self) -> None:
        self.log(
            "discord.voice_state",
            "Voice handshake complete. Endpoint found: %s",
            "south-korea1.discord.media:443",
        )
        try:
            raise connection_closed(1006)
        except discord.ConnectionClosed as error:
            self.log(
                "discord.voice_state",
                "Disconnected from voice... Reconnecting in %.2fs.",
                1.5,
                exc=error,
            )
        self.now += 2.25
        self.log(
            "discord.voice_state",
            "Voice handshake complete. Endpoint found: %s",
            "south-korea2.discord.media:443",
        )
        self.log("discord.voice_state", "Voice connection complete.")
        await self.finish_drops()

        self.assertEqual(len(self.events), 1)
        event, details = self.events[0]
        self.assertEqual(event, "voice_drop")
        self.assertEqual(details["close_code"], 1006)
        self.assertTrue(details["reconnected"])
        self.assertEqual(details["reconnect_seconds"], 2.25)
        self.assertEqual(details["endpoint_before"], "south-korea1.discord.media:443")
        self.assertEqual(details["endpoint_after"], "south-korea2.discord.media:443")
        self.assertTrue(details["endpoint_changed"])
        self.assertFalse(details["gateway_reconnected_nearby"])
        self.assertEqual(details["voice_probe"]["host"], "10.0.0.9")
        self.assertEqual(details["neutral_probe"]["host"], "10.0.0.1")
        self.assertEqual(details["hint"], "unknown")
        self.assertIsNone(self.monitor._pending_drop)

    async def test_repeated_drop_before_reconnect_counts_attempts(self) -> None:
        self.log("discord.voice_state", "Disconnected from voice... Reconnecting in %.2fs.", 1.0)
        self.log("discord.voice_state", "Disconnected from voice... Reconnecting in %.2fs.", 2.0)
        self.log("discord.voice_state", "Voice connection complete.")
        await self.finish_drops()

        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0][1]["attempts"], 2)

    async def test_close_code_from_message_arguments(self) -> None:
        self.log(
            "discord.voice_state",
            "Disconnected from voice by discord, close code %d.",
            4014,
        )
        self.log("discord.voice_state", "Voice connection complete.")
        await self.finish_drops()

        self.assertEqual(self.events[0][1]["close_code"], 4014)

    async def test_nearby_gateway_reconnect_is_flagged(self) -> None:
        self.log(
            "discord.gateway",
            "Shard ID %s has successfully RESUMED session %s.",
            None,
            "abc",
        )
        self.now += 20
        self.log("discord.voice_state", "Disconnected from voice... Reconnecting in %.2fs.", 1.0)
        self.log("discord.voice_state", "Voice connection complete.")
        await self.finish_drops()

        details = self.events[0][1]
        self.assertTrue(details["gateway_reconnected_nearby"])
        self.assertEqual(details["hint"], "bot_network")

    async def test_drop_without_reconnect_is_written_after_the_wait(self) -> None:
        with patch.object(diagnostics, "DROP_RECONNECT_WAIT_SECONDS", 0.01):
            self.now = 1000.0
            self.log(
                "discord.voice_state",
                "Disconnected from voice... Reconnecting in %.2fs.",
                1.0,
            )
            # Real time moves; the fake clock stays put, so wait via the event.
            pending = self.monitor._pending_drop
            pending.started_at = self.now - 1
            await self.finish_drops()

        details = self.events[0][1]
        self.assertFalse(details["reconnected"])
        self.assertIsNone(details["reconnect_seconds"])

    async def take_sample(self) -> None:
        await self.monitor.watch_once()
        self.now += 60
        await self.monitor.watch_once()

    async def test_pings_start_with_playback_and_sample_after_a_full_window(self) -> None:
        await self.monitor.watch_once()

        self.assertEqual([w.host for w in self.watchers], ["10.0.0.1", "10.0.0.9"])
        self.assertTrue(all(w.started for w in self.watchers))
        self.assertEqual(self.events, [])

        self.now += 30
        await self.monitor.watch_once()
        self.assertEqual(self.events, [])

        self.now += 30
        await self.monitor.watch_once()

        self.assertEqual(len(self.events), 1)
        event, details = self.events[0]
        self.assertEqual(event, "voice_sample")
        self.assertEqual(details["guild_id"], 42)
        self.assertEqual(details["voice_latency_ms"], 12)
        self.assertIsNone(details["voice_average_latency_ms"])
        self.assertEqual(details["gateway_latency_ms"], 50)
        self.assertEqual(details["neutral_path"]["host"], "10.0.0.1")
        self.assertEqual(details["voice_path"]["host"], "10.0.0.9")
        self.assertEqual(details["send_timing"], {"late_frames": 2})
        self.assertIn("load_1m", details["system"])
        self.assertEqual(self.monitor._last_sample["guild_id"], 42)
        self.assertEqual(len(self.watchers), 2)

    async def test_pings_stop_when_playback_stops(self) -> None:
        await self.monitor.watch_once()
        self.voice.playing = False

        await self.monitor.watch_once()

        self.assertTrue(all(w.stopped for w in self.watchers))
        self.assertIsNone(self.monitor._neutral_watcher)
        self.assertIsNone(self.monitor._voice_watcher)
        self.assertEqual(self.events, [])
        self.ping.assert_not_awaited()

    async def test_new_voice_server_gets_a_new_watcher(self) -> None:
        await self.monitor.watch_once()
        self.voice._connection.endpoint_ip = "10.0.0.10"

        await self.monitor.watch_once()

        hosts = [w.host for w in self.watchers]
        self.assertEqual(hosts, ["10.0.0.1", "10.0.0.9", "10.0.0.10"])
        self.assertTrue(self.watchers[1].stopped)
        self.assertFalse(self.watchers[0].stopped)

    async def test_drop_record_carries_path_windows_and_last_sample(self) -> None:
        await self.take_sample()
        self.events.clear()
        self.watchers[0].window["longest_outage_seconds"] = 3.5

        self.log("discord.voice_state", "Disconnected from voice... Reconnecting in %.2fs.", 1.0)
        self.log("discord.voice_state", "Voice connection complete.")
        await self.finish_drops()

        details = self.events[0][1]
        self.assertEqual(details["last_sample"]["guild_id"], 42)
        self.assertEqual(details["neutral_path"]["longest_outage_seconds"], 3.5)
        self.assertEqual(details["voice_path"]["host"], "10.0.0.9")
        self.assertEqual(details["hint"], "network_path")


class MonitorLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_hooks_discord_logs_and_stop_removes_the_hook(self) -> None:
        monitor = diagnostics.VoiceHealthMonitor(lambda: [])
        discord_logger = logging.getLogger("discord")

        with patch.object(diagnostics, "VOICE_HEALTH_LOG_ENABLED", True):
            monitor.start()
            monitor.start()
        own_handlers = lambda: [  # noqa: E731
            handler
            for handler in discord_logger.handlers
            if getattr(handler, "monitor", None) is monitor
        ]
        self.assertEqual(len(own_handlers()), 1)
        sampler = monitor._watch_task
        # The bot runs with INFO logging; test runners may leave the root at WARNING.
        voice_logger = logging.getLogger("discord.voice_state")
        previous_level = voice_logger.level
        voice_logger.setLevel(logging.INFO)
        try:
            voice_logger.info(
                "Voice handshake complete. Endpoint found: %s",
                "south-korea3.discord.media:443",
            )
        finally:
            voice_logger.setLevel(previous_level)
        self.assertEqual(monitor._endpoint, "south-korea3.discord.media:443")

        await monitor.stop()

        self.assertEqual(own_handlers(), [])
        self.assertTrue(sampler is None or sampler.cancelled())

    async def test_disabled_monitor_does_nothing(self) -> None:
        monitor = diagnostics.VoiceHealthMonitor(lambda: [])

        with patch.object(diagnostics, "VOICE_HEALTH_LOG_ENABLED", False):
            monitor.start()

        self.assertIsNone(monitor._loop)


def reply(epoch: float, seq: int, ms: float = 120.0) -> str:
    return f"[{epoch:.6f}] 64 bytes from 10.0.0.1: icmp_seq={seq} ttl=59 time={ms} ms\n"


def no_answer(epoch: float, seq: int) -> str:
    return f"[{epoch:.6f}] no answer yet for icmp_seq={seq}\n"


class PathWatcherParsingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.watcher = diagnostics.PathWatcher("10.0.0.1", interval=0.5)

    def feed(self, *lines: str) -> None:
        for line in lines:
            self.watcher.feed_line(line)

    def test_replies_only(self) -> None:
        self.feed("PING 10.0.0.1 (10.0.0.1) 56(84) bytes of data.\n")
        self.feed(reply(100.0, 1, 120.0), reply(100.5, 2, 130.0))

        window = self.watcher.take_window()

        self.assertEqual(window["sent"], 2)
        self.assertEqual(window["lost"], 0)
        self.assertEqual(window["loss_percent"], 0.0)
        self.assertEqual(window["rtt_avg_ms"], 125.0)
        self.assertEqual(window["rtt_max_ms"], 130.0)
        self.assertEqual(window["outages"], 0)
        self.assertEqual(window["longest_outage_seconds"], 0.0)
        self.assertIsNone(window["longest_outage_started_at"])

    def test_consecutive_losses_form_an_outage_with_its_start_time(self) -> None:
        self.feed(reply(100.0, 1))
        self.feed(*(no_answer(100.5 + 0.5 * n, 2 + n) for n in range(6)))
        self.feed(reply(103.5, 8))
        self.feed(no_answer(104.5, 9), reply(105.0, 10))

        window = self.watcher.take_window()

        self.assertEqual(window["sent"], 10)
        self.assertEqual(window["lost"], 7)
        self.assertEqual(window["outages"], 1)
        self.assertEqual(window["longest_outage_seconds"], 3.0)
        self.assertEqual(
            window["longest_outage_started_at"],
            diagnostics.epoch_to_local(100.0),
        )

    def test_late_reply_and_icmp_error_are_not_double_counted(self) -> None:
        self.feed(
            "[100.500000] From 10.0.0.254 icmp_seq=1 Destination Host Unreachable\n",
            no_answer(100.5, 1),
            reply(100.9, 1),
            reply(101.0, 2),
        )

        window = self.watcher.take_window()

        self.assertEqual(window["sent"], 2)
        self.assertEqual(window["lost"], 1)
        self.assertEqual(window["late_replies"], 1)

    def test_outage_in_progress_carries_into_the_next_window(self) -> None:
        self.feed(reply(100.0, 1), no_answer(100.5, 2), no_answer(101.0, 3), no_answer(101.5, 4))

        first = self.watcher.take_window()
        self.feed(no_answer(102.0, 5), reply(102.5, 6))
        second = self.watcher.take_window()

        self.assertEqual(first["outages"], 1)
        self.assertEqual(first["longest_outage_seconds"], 1.5)
        self.assertEqual(second["sent"], 2)
        self.assertEqual(second["lost"], 1)
        self.assertEqual(second["outages"], 1)
        self.assertEqual(second["longest_outage_seconds"], 2.0)

    def test_short_blip_is_not_an_outage(self) -> None:
        self.feed(reply(100.0, 1), no_answer(100.5, 2), reply(101.0, 3))

        window = self.watcher.take_window()

        self.assertEqual(window["outages"], 0)
        self.assertEqual(window["longest_outage_seconds"], 0.5)

    def test_empty_window(self) -> None:
        window = self.watcher.peek_window()

        self.assertEqual(window["sent"], 0)
        self.assertIsNone(window["loss_percent"])
        self.assertNotIn("rtt_avg_ms", window)


class FakePingProcess:
    def __init__(self, lines: list[bytes], *, block: bool = False) -> None:
        self.stdout = asyncio.StreamReader()
        for line in lines:
            self.stdout.feed_data(line)
        if not block:
            self.stdout.feed_eof()
        self.returncode = None if block else 2
        self.killed = False

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self.stdout.feed_eof()

    async def wait(self) -> int:
        return self.returncode


class PathWatcherProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_streams_lines_and_kills_ping_on_stop(self) -> None:
        process = FakePingProcess([reply(100.0, 1).encode()], block=True)
        spawn = AsyncMock(return_value=process)
        watcher = diagnostics.PathWatcher("10.0.0.1", interval=0.5, spawn=spawn)

        watcher.start()
        for _ in range(5):
            await asyncio.sleep(0)
        await watcher.stop()

        self.assertEqual(spawn.await_args.args[:6], ("ping", "-n", "-D", "-O", "-i", "0.5"))
        self.assertEqual(spawn.await_args.args[6], "10.0.0.1")
        self.assertEqual(watcher.peek_window()["sent"], 1)
        self.assertTrue(process.killed)

    async def test_exited_ping_is_reported_and_restarted(self) -> None:
        processes = [FakePingProcess([]), FakePingProcess([], block=True)]
        spawn = AsyncMock(side_effect=processes)
        watcher = diagnostics.PathWatcher("10.0.0.1", spawn=spawn)

        with patch.object(diagnostics, "PING_RESTART_SECONDS", 0):
            watcher.start()
            for _ in range(10):
                await asyncio.sleep(0)
            window = watcher.take_window()
            await watcher.stop()

        self.assertEqual(spawn.await_count, 2)
        self.assertEqual(window["error"], "ping exited with 2")

    async def test_missing_ping_stops_the_watcher(self) -> None:
        spawn = AsyncMock(side_effect=FileNotFoundError("ping"))
        watcher = diagnostics.PathWatcher("10.0.0.1", spawn=spawn)

        watcher.start()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        self.assertIn("ping unavailable", watcher.peek_window()["error"])
        await watcher.stop()


@unittest.skipUnless(sys.platform.startswith("linux"), "uses the system ping")
class PingHostTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_ping_binary_is_reported(self) -> None:
        with patch.object(
            diagnostics.asyncio,
            "create_subprocess_exec",
            new=AsyncMock(side_effect=FileNotFoundError("ping")),
        ):
            result = await diagnostics.ping_host("10.0.0.1", count=1)

        self.assertEqual(result["host"], "10.0.0.1")
        self.assertIn("ping unavailable", result["error"])


if __name__ == "__main__":
    unittest.main()
