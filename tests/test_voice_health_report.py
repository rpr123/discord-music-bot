import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from devtools import voice_health_report as report


def sample(timestamp: str, *, loss: float = 0.0, late: int = 0) -> dict:
    return {
        "timestamp": timestamp,
        "event": "voice_sample",
        "voice_latency_ms": 9,
        "neutral_probe": {"loss_percent": loss, "rtt_avg_ms": 122.0},
        "voice_probe": {"loss_percent": 100.0},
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
            sample("2026-12-03T21:40:00.000+09:00", loss=20.0, late=3),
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
        self.assertIn("neutral_probe: 3 probes, 1 with loss (max 20%)", text)
        self.assertIn("voice_probe: 3 probes, 3 with loss, no replies", text)
        self.assertIn("1 samples with late frames, max late 80 ms", text)
        self.assertIn("DROP code=1006 reconnect=2.1s", text)
        self.assertIn("voice=err", text)
        self.assertIn("hint=network_path", text)

    def test_around_lists_only_nearby_records_in_order(self) -> None:
        lines = self.run_report("--around", "2026-12-03T21:42:00+09:00", "--minutes", "5").splitlines()

        self.assertEqual(len(lines), 2)
        self.assertIn("sample neutral=20%/122ms", lines[0])
        self.assertIn("late=3(max 80ms)", lines[0])
        self.assertIn("DROP", lines[1])

    def test_empty_log(self) -> None:
        self.log.unlink()
        (self.log.parent / "voice-health.jsonl.1").unlink()

        self.assertEqual(self.run_report().strip(), "no voice health records yet")


if __name__ == "__main__":
    unittest.main()
