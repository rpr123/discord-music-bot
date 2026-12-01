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


class VoiceHealthMonitorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.now = 1000.0
        self.voice = FakeVoice()
        self.events: list[tuple[str, dict]] = []
        self.monitor = diagnostics.VoiceHealthMonitor(
            lambda: [(42, self.voice)],
            clock=lambda: self.now,
            write=lambda event, **details: self.events.append((event, details)),
        )

    async def asyncSetUp(self) -> None:
        self.monitor._loop = asyncio.get_running_loop()
        self.ping = AsyncMock(side_effect=lambda host: {"host": host, "loss_percent": 0.0})
        self.status = AsyncMock(return_value={"incidents": []})
        self.patches = [
            patch.object(diagnostics, "ping_host", new=self.ping),
            patch.object(diagnostics, "fetch_discord_incidents", new=self.status),
            patch.object(diagnostics, "VOICE_HEALTH_PROBE_HOST", "10.0.0.1"),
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

    async def test_sample_records_path_latency_and_send_timing(self) -> None:
        await self.monitor.sample_once()

        self.assertEqual(len(self.events), 1)
        event, details = self.events[0]
        self.assertEqual(event, "voice_sample")
        self.assertEqual(details["guild_id"], 42)
        self.assertEqual(details["voice_latency_ms"], 12)
        self.assertIsNone(details["voice_average_latency_ms"])
        self.assertEqual(details["gateway_latency_ms"], 50)
        self.assertEqual(details["voice_probe"]["host"], "10.0.0.9")
        self.assertEqual(details["send_timing"], {"late_frames": 2})
        self.assertIn("load_1m", details["system"])
        self.assertEqual(self.monitor._last_sample["guild_id"], 42)

    async def test_idle_voice_is_not_sampled(self) -> None:
        self.voice.playing = False

        await self.monitor.sample_once()

        self.assertEqual(self.events, [])
        self.ping.assert_not_awaited()

    async def test_drop_record_carries_the_last_sample(self) -> None:
        await self.monitor.sample_once()
        self.events.clear()

        self.log("discord.voice_state", "Disconnected from voice... Reconnecting in %.2fs.", 1.0)
        self.log("discord.voice_state", "Voice connection complete.")
        await self.finish_drops()

        self.assertEqual(self.events[0][1]["last_sample"]["guild_id"], 42)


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
        sampler = monitor._sampler_task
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
