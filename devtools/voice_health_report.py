"""Summarize logs/voice-health.jsonl to find why playback cut out.

    python devtools/voice_health_report.py
    python devtools/voice_health_report.py --around "2026-12-03 21:40" --minutes 5

Without --around it prints path and send-thread statistics over all samples
and every voice drop. With --around it lists the records near a time when
someone heard a cut, one line each.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable


DEFAULT_LOG = Path(__file__).resolve().parent.parent / "logs" / "voice-health.jsonl"


def log_files(path: Path) -> list[Path]:
    rotated = sorted(
        path.parent.glob(path.name + ".*"),
        key=lambda candidate: candidate.suffix,
        reverse=True,
    )
    return [candidate for candidate in [*rotated, path] if candidate.is_file()]


def load_records(paths: Iterable[Path]) -> list[dict[str, Any]]:
    records = []
    for path in paths:
        with path.open(encoding="utf-8") as log_file:
            for line in log_file:
                try:
                    record = json.loads(line)
                    record["_time"] = datetime.fromisoformat(record["timestamp"])
                except (ValueError, KeyError, TypeError):
                    continue
                records.append(record)
    records.sort(key=lambda record: record["_time"])
    return records


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * fraction))]


def probe_summary(samples: list[dict[str, Any]], key: str) -> str:
    probes = [sample.get(key) or {} for sample in samples]
    losses = [p["loss_percent"] for p in probes if isinstance(p.get("loss_percent"), (int, float))]
    rtts = [p["rtt_avg_ms"] for p in probes if isinstance(p.get("rtt_avg_ms"), (int, float))]
    if not losses:
        return f"{key}: no data"
    lossy = sum(loss > 0 for loss in losses)
    return (
        f"{key}: {len(losses)} probes, {lossy} with loss (max {max(losses):.0f}%), "
        f"rtt median {statistics.median(rtts):.1f} ms, p95 {percentile(rtts, 0.95):.1f} ms"
        if rtts
        else f"{key}: {len(losses)} probes, {lossy} with loss, no replies"
    )


def format_probe(probe: dict[str, Any] | None) -> str:
    if not probe:
        return "-"
    if "error" in probe:
        return "err"
    loss = probe.get("loss_percent")
    rtt = probe.get("rtt_avg_ms")
    if loss is None:
        return "?"
    return f"{loss:.0f}%/{rtt:.0f}ms" if rtt is not None else f"{loss:.0f}%"


def format_record(record: dict[str, Any]) -> str:
    time_text = record["_time"].strftime("%m-%d %H:%M:%S")
    if record.get("event") == "voice_drop":
        return (
            f"{time_text} DROP code={record.get('close_code')} "
            f"reconnect={record.get('reconnect_seconds')}s "
            f"endpoint_changed={record.get('endpoint_changed')} "
            f"gateway_nearby={record.get('gateway_reconnected_nearby')} "
            f"neutral={format_probe(record.get('neutral_probe'))} "
            f"voice={format_probe(record.get('voice_probe'))} "
            f"incidents={len((record.get('discord_status') or {}).get('incidents') or [])} "
            f"hint={record.get('hint')}"
        )
    timing = record.get("send_timing") or {}
    system = record.get("system") or {}
    return (
        f"{time_text} sample neutral={format_probe(record.get('neutral_probe'))} "
        f"voice={format_probe(record.get('voice_probe'))} "
        f"voice_hb={record.get('voice_latency_ms')}ms "
        f"late={timing.get('late_frames', '-')}(max {timing.get('max_late_ms', '-')}ms) "
        f"dry={timing.get('buffer_dry_events', '-')} "
        f"cpu={system.get('busy_percent', '-')}% steal={system.get('steal_percent', '-')}%"
    )


def summarize(records: list[dict[str, Any]]) -> list[str]:
    samples = [r for r in records if r.get("event") == "voice_sample"]
    drops = [r for r in records if r.get("event") == "voice_drop"]
    if not records:
        return ["no voice health records yet"]
    lines = [
        f"{records[0]['_time']:%Y-%m-%d %H:%M} ~ {records[-1]['_time']:%Y-%m-%d %H:%M}: "
        f"{len(samples)} samples, {len(drops)} drops",
        probe_summary(samples, "neutral_probe"),
        probe_summary(samples, "voice_probe"),
    ]
    timings = [s.get("send_timing") or {} for s in samples]
    late_samples = sum((t.get("late_frames") or 0) > 0 for t in timings)
    lines.append(
        f"send thread: {late_samples} samples with late frames, "
        f"max late {max((t.get('max_late_ms') or 0) for t in timings) if timings else 0} ms, "
        f"buffer ran dry {sum(t.get('buffer_dry_events') or 0 for t in timings)} times"
    )
    steals = [(s.get("system") or {}).get("steal_percent") for s in samples]
    steals = [value for value in steals if isinstance(value, (int, float))]
    if steals:
        lines.append(f"cpu steal: max {max(steals):.1f}%")
    if drops:
        lines.append("drops:")
        lines.extend("  " + format_record(drop) for drop in drops)
    return lines


def around(records: list[dict[str, Any]], moment: datetime, minutes: float) -> list[str]:
    window = timedelta(minutes=minutes)
    nearby = [r for r in records if abs(r["_time"] - moment) <= window]
    if not nearby:
        return [f"no records within {minutes:g} minutes of {moment:%Y-%m-%d %H:%M}"]
    return [format_record(record) for record in nearby]


def parse_moment(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo else moment.astimezone()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG)
    parser.add_argument("--around", help='local time such as "2026-12-03 21:40"')
    parser.add_argument("--minutes", type=float, default=5.0)
    args = parser.parse_args(argv)

    records = load_records(log_files(args.log))
    if args.around:
        lines = around(records, parse_moment(args.around), args.minutes)
    else:
        lines = summarize(records)
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
