#!/usr/bin/env python3
"""Parse and summarize latency telemetry from a cecli computer-use goal run.

Accepts a ``transcript.jsonl`` path, a goal artifact directory containing
``transcript.jsonl``, or ``-`` to read JSONL from stdin. Works with both
explicit ``step_timing`` events and older transcripts containing only
``step_started`` / ``action_selected`` / ``step_finished`` timestamps.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Mapping, Optional

_PHASE_KEYS = ("observe_ms", "plan_ms", "execute_ms", "delay_ms", "total_ms")


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    """Parse CLI arguments."""

    parser = argparse.ArgumentParser(
        description="Parse telemetry from a cecli computer-use transcript.jsonl file."
    )
    parser.add_argument(
        "path",
        help="Path to transcript.jsonl, a goal directory containing it, or '-' for stdin.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON summary instead of a text report.",
    )
    parser.add_argument(
        "--no-steps",
        action="store_true",
        help="Omit the per-step latency table.",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=5,
        help="Number of slowest steps to highlight (default: 5).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    """Run the telemetry parser CLI."""

    args = parse_args(argv)
    events = _load_events(args.path)

    if not events:
        print("No telemetry events found.", file=sys.stderr)
        return 1

    report = summarize_events(events, top_n=max(0, args.top))

    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=False))
    else:
        print(format_report(report, show_steps=not args.no_steps))

    return 0


def summarize_events(
    events: list[dict[str, Any]],
    *,
    top_n: int = 5,
) -> dict[str, Any]:
    """Aggregate goal metadata, per-step timings, and bottleneck statistics."""

    goal_meta: dict[str, Any] = {
        "goal": None,
        "status": None,
        "max_steps": None,
        "started_ts": None,
        "finished_ts": None,
        "duration_ms": None,
    }
    step_timings: dict[int, dict[str, Any]] = {}
    fallback_steps: dict[int, dict[str, Any]] = {}
    lookahead_cancel_events = 0
    grounding_hits = 0
    grounding_misses = 0
    has_grounding_stats = False
    latest_stream_stats: Optional[dict[str, Any]] = None

    for entry in events:
        event_name = entry.get("event")
        ts = _as_float(entry.get("ts"))

        if event_name == "goal_started":
            goal_meta["goal"] = entry.get("goal")
            goal_meta["max_steps"] = entry.get("max_steps")
            goal_meta["started_ts"] = ts
        elif event_name in ("goal_finished", "goal_summary"):
            goal_meta["status"] = entry.get("status")
            goal_meta["finished_ts"] = ts
            usage = entry.get("usage")

            if isinstance(usage, Mapping):
                goal_meta["usage"] = dict(usage)
        elif event_name == "lookahead_cancelled":
            lookahead_cancel_events += 1
        elif event_name == "step_timing":
            step_idx = _as_int(entry.get("step"))

            if step_idx is None:
                continue

            row = _normalize_step_timing(entry)
            step_timings[step_idx] = row

            if isinstance(entry.get("grounding_stats"), Mapping):
                has_grounding_stats = True
                g_stats = entry["grounding_stats"]
                grounding_hits += _as_int(g_stats.get("hits")) or 0
                grounding_misses += _as_int(g_stats.get("misses")) or 0
            elif "grounding_cache_hits" in entry or "grounding_cache_misses" in entry:
                has_grounding_stats = True
                grounding_hits += _as_int(entry.get("grounding_cache_hits")) or 0
                grounding_misses += _as_int(entry.get("grounding_cache_misses")) or 0

            if isinstance(entry.get("planner_stream_stats"), Mapping):
                latest_stream_stats = dict(entry["planner_stream_stats"])
        elif event_name in ("step_started", "action_selected", "step_finished"):
            step_idx = _as_int(entry.get("step"))

            if step_idx is None:
                continue

            bucket = fallback_steps.setdefault(step_idx, {"step": step_idx})

            if event_name == "step_started":
                bucket["started_ts"] = ts
            elif event_name == "action_selected":
                bucket["action_ts"] = ts
                bucket["action"] = entry.get("action")
            elif event_name == "step_finished":
                bucket["finished_ts"] = ts
                result = entry.get("result")

                if isinstance(result, Mapping):
                    bucket["action"] = bucket.get("action") or result.get("action")
                    bucket["status"] = result.get("status")

                if isinstance(entry.get("planner_stream_stats"), Mapping):
                    latest_stream_stats = dict(entry["planner_stream_stats"])

    source = "step_timing" if step_timings else "timestamps_fallback"

    if step_timings:
        steps = [step_timings[idx] for idx in sorted(step_timings)]
    else:
        steps = [_fallback_row(fallback_steps[idx]) for idx in sorted(fallback_steps)]

    if goal_meta["started_ts"] is None and events:
        first_ts = _as_float(events[0].get("ts"))
        goal_meta["started_ts"] = first_ts

    if goal_meta["finished_ts"] is None and events:
        last_ts = _as_float(events[-1].get("ts"))
        goal_meta["finished_ts"] = last_ts

    if goal_meta["started_ts"] is not None and goal_meta["finished_ts"] is not None:
        goal_meta["duration_ms"] = round(
            max(0.0, (goal_meta["finished_ts"] - goal_meta["started_ts"]) * 1000.0),
            2,
        )

    phases: dict[str, dict[str, Any]] = {}
    total_step_ms = sum(s["total_ms"] for s in steps if s.get("total_ms") is not None)

    for key in _PHASE_KEYS:
        values = [float(s[key]) for s in steps if s.get(key) is not None]

        if not values:
            continue

        phase_sum = sum(values)
        share_pct = (
            round((phase_sum / total_step_ms) * 100.0, 1)
            if total_step_ms > 0.0 and key != "total_ms"
            else (100.0 if key == "total_ms" and total_step_ms > 0.0 else None)
        )
        phases[key] = {
            "count": len(values),
            "sum_ms": round(phase_sum, 2),
            "min_ms": round(min(values), 2),
            "p50_ms": round(_percentile(values, 50), 2),
            "p95_ms": round(_percentile(values, 95), 2),
            "max_ms": round(max(values), 2),
            "mean_ms": round(phase_sum / len(values), 2),
            "share_pct": share_pct,
        }

    dominant_phase = None
    non_total_phases = {
        k: v for k, v in phases.items() if k != "total_ms" and v.get("sum_ms") is not None
    }

    if non_total_phases:
        dominant_phase = max(non_total_phases.items(), key=lambda item: item[1]["sum_ms"])[0]

    slowest_steps = sorted(
        [s for s in steps if s.get("total_ms") is not None],
        key=lambda item: item["total_ms"],
        reverse=True,
    )[:top_n]

    unchanged_count = sum(1 for s in steps if s.get("frame_unchanged"))
    lookahead_cancelled_steps = sum(1 for s in steps if s.get("lookahead_cancelled"))
    grounding_total = grounding_hits + grounding_misses
    grounding_summary: Optional[dict[str, Any]] = None

    if has_grounding_stats:
        grounding_summary = {
            "hits": grounding_hits,
            "misses": grounding_misses,
            "hit_rate_pct": (
                round((grounding_hits / grounding_total) * 100.0, 1)
                if grounding_total > 0
                else None
            ),
        }

    return {
        "source": source,
        "goal": goal_meta,
        "step_count": len(steps),
        "screen_unchanged_steps": unchanged_count,
        "lookahead_cancelled_events": lookahead_cancel_events,
        "lookahead_cancelled_steps": lookahead_cancelled_steps,
        "grounding_cache": grounding_summary,
        "planner_stream_stats": latest_stream_stats,
        "dominant_phase": dominant_phase,
        "phases": phases,
        "slowest_steps": slowest_steps,
        "steps": steps,
    }


def format_report(report: Mapping[str, Any], *, show_steps: bool = True) -> str:
    """Render a human-readable latency report."""

    lines: list[str] = []
    goal = report.get("goal") or {}
    lines.append("=== Computer-Use Telemetry Summary ===")

    if goal.get("goal"):
        lines.append(f"Goal: {goal['goal']}")

    meta_parts = [f"source={report.get('source')}"]

    if goal.get("status"):
        meta_parts.append(f"status={goal['status']}")

    meta_parts.append(f"steps={report.get('step_count', 0)}")

    if goal.get("duration_ms") is not None:
        meta_parts.append(f"duration={goal['duration_ms']:.1f} ms")

    lines.append("Run: " + ", ".join(meta_parts))

    if report.get("dominant_phase"):
        lines.append(f"Dominant phase: {report['dominant_phase']}")

    lookahead_cancelled = max(
        int(report.get("lookahead_cancelled_events", 0) or 0),
        int(report.get("lookahead_cancelled_steps", 0) or 0),
    )
    lines.append(
        "Signals: "
        f"screen_unchanged={report.get('screen_unchanged_steps', 0)}, "
        f"lookahead_cancelled={lookahead_cancelled}"
    )

    grounding = report.get("grounding_cache")

    if isinstance(grounding, Mapping):
        hit_rate = grounding.get("hit_rate_pct")
        rate_str = f"{hit_rate:.1f}%" if hit_rate is not None else "n/a"
        lines.append(
            f"Grounding cache: hits={grounding.get('hits', 0)}, "
            f"misses={grounding.get('misses', 0)}, hit_rate={rate_str}"
        )

    stream_stats = report.get("planner_stream_stats")

    if isinstance(stream_stats, Mapping) and stream_stats:
        interesting = ", ".join(
            f"{k}={stream_stats[k]}"
            for k in sorted(stream_stats)
            if isinstance(stream_stats[k], (int, float, bool, str))
        )

        if interesting:
            lines.append(f"Planner stream stats: {interesting}")

    phases = report.get("phases") or {}

    if phases:
        lines.append("")
        lines.append("Phase Latency (ms):")
        lines.append(
            f"  {'phase':<12} {'n':>4} {'min':>8} {'p50':>8} {'p95':>8} {'max':>8} {'mean':>8} {'share':>7}"
        )

        for key in _PHASE_KEYS:
            if key not in phases:
                continue

            p = phases[key]
            share = f"{p['share_pct']:.1f}%" if p.get("share_pct") is not None else "-"
            lines.append(
                f"  {key:<12} {p['count']:>4} {p['min_ms']:>8.1f} {p['p50_ms']:>8.1f} "
                f"{p['p95_ms']:>8.1f} {p['max_ms']:>8.1f} {p['mean_ms']:>8.1f} {share:>7}"
            )

    slowest = report.get("slowest_steps") or []

    if slowest:
        lines.append("")
        lines.append("Slowest Steps:")

        for row in slowest:
            lines.append(
                f"  step {row.get('step')}: {row.get('action') or '?'} "
                f"({row.get('status') or '?'}) total={_fmt_ms(row.get('total_ms'))} "
                f"[obs={_fmt_ms(row.get('observe_ms'))}, plan={_fmt_ms(row.get('plan_ms'))}, "
                f"exec={_fmt_ms(row.get('execute_ms'))}, delay={_fmt_ms(row.get('delay_ms'))}]"
            )

    steps = report.get("steps") or []

    if show_steps and steps:
        lines.append("")
        lines.append("Per-Step Breakdown:")
        lines.append(
            f"  {'step':>4} {'action':<14} {'status':<10} {'obs':>8} {'plan':>8} "
            f"{'exec':>8} {'delay':>8} {'total':>8} {'flags'}"
        )

        for row in steps:
            flags: list[str] = []

            if row.get("frame_unchanged"):
                flags.append("unchanged")

            if row.get("lookahead_cancelled"):
                flags.append("la_cancel")

            g = row.get("grounding_stats")

            if isinstance(g, Mapping) and (g.get("hits") or g.get("misses")):
                flags.append(f"g={g.get('hits', 0)}h/{g.get('misses', 0)}m")

            lines.append(
                f"  {row.get('step', '?'):>4} {str(row.get('action') or '?')[:14]:<14} "
                f"{str(row.get('status') or '?')[:10]:<10} "
                f"{_fmt_ms(row.get('observe_ms')):>8} {_fmt_ms(row.get('plan_ms')):>8} "
                f"{_fmt_ms(row.get('execute_ms')):>8} {_fmt_ms(row.get('delay_ms')):>8} "
                f"{_fmt_ms(row.get('total_ms')):>8} {' '.join(flags)}"
            )

    return "\n".join(lines)


def _load_events(target: str) -> list[dict[str, Any]]:
    if target == "-":
        raw_lines = sys.stdin.read().splitlines()
    else:
        path = Path(target)

        if path.is_dir():
            path = path / "transcript.jsonl"

        raw_lines = path.read_text(encoding="utf-8").splitlines()

    events: list[dict[str, Any]] = []

    for line in raw_lines:
        stripped = line.strip()

        if not stripped:
            continue

        try:
            item = json.loads(stripped)
        except json.JSONDecodeError:
            continue

        if isinstance(item, dict):
            events.append(item)

    return events


def _extract_grounding_stats(entry: Mapping[str, Any]) -> Optional[dict[str, int]]:
    if isinstance(entry.get("grounding_stats"), Mapping):
        return {
            "hits": _as_int(entry["grounding_stats"].get("hits")) or 0,
            "misses": _as_int(entry["grounding_stats"].get("misses")) or 0,
        }

    if "grounding_cache_hits" in entry or "grounding_cache_misses" in entry:
        return {
            "hits": _as_int(entry.get("grounding_cache_hits")) or 0,
            "misses": _as_int(entry.get("grounding_cache_misses")) or 0,
        }

    return None


def _normalize_step_timing(entry: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "step": _as_int(entry.get("step")),
        "action": entry.get("action"),
        "status": entry.get("status"),
        "frame_id": entry.get("frame_id"),
        "frame_unchanged": bool(entry.get("frame_unchanged")),
        "lookahead_cancelled": bool(entry.get("lookahead_cancelled")),
        "elapsed_since_last_action_ms": _as_int(entry.get("elapsed_since_last_action_ms")),
        "observe_ms": _as_float(entry.get("observe_ms")),
        "plan_ms": _as_float(entry.get("plan_ms")),
        "execute_ms": _as_float(entry.get("execute_ms")),
        "delay_ms": _as_float(entry.get("delay_ms")),
        "total_ms": _as_float(entry.get("total_ms")),
        "grounding_stats": _extract_grounding_stats(entry),
    }


def _fallback_row(bucket: Mapping[str, Any]) -> dict[str, Any]:
    started = _as_float(bucket.get("started_ts"))
    action_ts = _as_float(bucket.get("action_ts"))
    finished = _as_float(bucket.get("finished_ts"))
    plan_ms = (
        round(max(0.0, (action_ts - started) * 1000.0), 2)
        if started is not None and action_ts is not None
        else None
    )
    execute_ms = (
        round(max(0.0, (finished - action_ts) * 1000.0), 2)
        if action_ts is not None and finished is not None
        else None
    )
    total_ms = (
        round(max(0.0, (finished - started) * 1000.0), 2)
        if started is not None and finished is not None
        else None
    )
    return {
        "step": bucket.get("step"),
        "action": bucket.get("action"),
        "status": bucket.get("status"),
        "frame_id": None,
        "frame_unchanged": False,
        "lookahead_cancelled": False,
        "elapsed_since_last_action_ms": None,
        "observe_ms": None,
        "plan_ms": plan_ms,
        "execute_ms": execute_ms,
        "delay_ms": None,
        "total_ms": total_ms,
        "grounding_stats": None,
    }


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)

    if not ordered:
        return 0.0

    if len(ordered) == 1:
        return ordered[0]

    rank = (pct / 100.0) * (len(ordered) - 1)
    low = int(math.floor(rank))
    high = int(math.ceil(rank))

    if low == high:
        return ordered[low]

    frac = rank - low
    return ordered[low] + (ordered[high] - ordered[low]) * frac


def _as_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None

    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None

    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _fmt_ms(value: Optional[float]) -> str:
    return f"{value:.1f}" if value is not None else "-"


if __name__ == "__main__":
    raise SystemExit(main())
