import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from devtools import voice_health_report as report


def sample(
    timestamp: str,
    *,
    lost: int = 0,
    outage: float = 0.0,
    outage_at: str | None = None,
    late: int = 0,
) -> dict:
    return {
        "timestamp": timestamp,
        "event": "voice_sample",
        "voice_latency_ms": 9,
        "neutral_path": {
            "host": "10.0.0.1",
            "sent": 120,
            "lost": lost,
            "outages": 1 if outage >= 1 else 0,
            "longest_outage_seconds": outage,
            "longest_outage_started_at": outage_at,
            "rtt_avg_ms": 122.0,
        },
        "voice_path": {"host": "10.0.0.9", "sent": 120, "lost": 120, "longest_outage_seconds": 60.0},
        "send_timing": {"late_frames": late, "max_late_ms": 80 if late else 0, "buffer_dry_events": 0},
        "system": {"busy_percent": 12.0, "steal_percent": 3.0},
    }


DROP = {
    "timestamp": "2026-12-03T21:41:30.000+09:00",
    "event": "voice_drop",
    "close_code": 1006,
    "reconnect_seconds": 2.1,
    "endpoint_changed": False,
    "gateway_reconnected_nearby": False,
    "neutral_probe": {"loss_percent": 30.0, "rtt_avg_ms": 150.0},
    "voice_probe": {"error": "ping unavailable"},
    "discord_status": {"incidents": []},
    "hint": "network_path",
}


class VoiceHealthReportTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.log = Path(directory.name) / "voice-health.jsonl"
        older = [sample("2026-12-03T21:30:00.000+09:00")]
        newer = [
            sample(
                "2026-12-03T21:40:00.000+09:00",
                lost=7,
                outage=3.0,
                outage_at="2026-12-03T21:39:41.000+09:00",
                late=3,
            ),
            DROP,
            sample("2026-12-03T22:30:00.000+09:00"),
        ]
        (self.log.parent / "voice-health.jsonl.1").write_text(
            "".join(json.dumps(record) + "\n" for record in older),
            encoding="utf-8",
        )
        self.log.write_text(
            "".join(json.dumps(record) + "\n" for record in newer) + "not json\n",
            encoding="utf-8",
        )

    def run_report(self, *args: str) -> str:
        output = io.StringIO()
        with redirect_stdout(output):
            report.main(["--log", str(self.log), *args])
        return output.getvalue()

    def test_summary_covers_rotated_files_and_lists_drops(self) -> None:
        text = self.run_report()

        self.assertIn("3 samples, 1 drops", text)
        self.assertIn(
            "neutral_path: 360 pings, 7 lost (1.94%), 1 minutes with an outage >= 1s, "
            "longest 3.0s at 2026-12-03T21:39:41.000+09:00, rtt median 122.0 ms",
            text,
        )
        self.assertIn("voice_path: 360 pings, no replies (host ignores ping)", text)
        self.assertIn("path outages >= 1s:", text)
        self.assertIn("2026-12-03T21:39:41.000+09:00 neutral_path 3.0s", text)
        self.assertNotIn("voice_path 60.0s", text)
        self.assertIn("1 samples with late frames, max late 80 ms", text)
        self.assertIn("DROP code=1006 reconnect=2.1s", text)
        self.assertIn("voice=err", text)
        self.assertIn("hint=network_path", text)

    def test_around_lists_only_nearby_records_in_order(self) -> None:
        lines = self.run_report("--around", "2026-12-03T21:42:00+09:00", "--minutes", "5").splitlines()

        self.assertEqual(len(lines), 2)
        self.assertIn("sample neutral=[7/120 lost max 3.0s]", lines[0])
        self.assertIn("late=3(max 80ms)", lines[0])
        self.assertIn("DROP", lines[1])

    def test_empty_log(self) -> None:
        self.log.unlink()
        (self.log.parent / "voice-health.jsonl.1").unlink()

        self.assertEqual(self.run_report().strip(), "no voice health records yet")


if __name__ == "__main__":
    unittest.main()
