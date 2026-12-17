"""Turn the crash table into the numbers a writeup needs: measured, never estimated.

Used by ``python scripts/btm_aws.py report``. Pure functions, so they are tested offline.
"""

from __future__ import annotations

import statistics
from collections import Counter
from datetime import datetime
from typing import Any


def _stamp(value: object) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct / 100 * (len(ordered) - 1))))
    return ordered[index]


def summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
    crashes = [i for i in items if i.get("sk", "META") == "META" and i.get("crash_id")]
    statuses = Counter(str(i.get("status")) for i in crashes)
    diagnoses = [i["diagnosis"] for i in crashes if isinstance(i.get("diagnosis"), dict)]
    sources = Counter(str(d.get("diagnosis_source")) for d in diagnoses)
    agent = [d for d in diagnoses if d.get("diagnosis_source") == "AGENT"]
    fresh_agent = [d for d in agent if not d.get("reused_from")]
    latencies = [float(d["latency_ms"]) / 1000 for d in fresh_agent if d.get("latency_ms") is not None]
    usages = [d["usage"] for d in fresh_agent if isinstance(d.get("usage"), dict)]
    cited = [d for d in agent if d.get("citations")]

    ttr: list[float] = []
    for crash in crashes:
        resolution = crash.get("resolution")
        if not isinstance(resolution, dict):
            continue
        start, end = _stamp(crash.get("created_at")), _stamp(resolution.get("accepted_at"))
        if start and end and end >= start:
            ttr.append((end - start).total_seconds())

    return {
        "crashes": len(crashes),
        "by_status": dict(sorted(statuses.items())),
        "pii_blocked": statuses.get("PII_BLOCKED", 0),
        "diagnoses": len(diagnoses),
        "agent": sources.get("AGENT", 0),
        "fallback": sources.get("FALLBACK_RULES", 0),
        "reused": sum(1 for d in agent if d.get("reused_from")),
        "agent_with_citations": len(cited),
        "model_calls": len(fresh_agent),
        "diagnosis_p50_s": _percentile(latencies, 50),
        "diagnosis_p90_s": _percentile(latencies, 90),
        "input_tokens": sum(int(u.get("input_tokens", 0)) for u in usages),
        "output_tokens": sum(int(u.get("output_tokens", 0)) for u in usages),
        "resolved": len(ttr),
        "ttr_median_s": statistics.median(ttr) if ttr else None,
        "ttr_fastest_s": min(ttr) if ttr else None,
        "model_ids": sorted({str(d["model_id"]) for d in fresh_agent if d.get("model_id")}),
    }


def _duration(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    total = int(seconds)
    if total < 60:
        return f"{seconds:.1f} s" if seconds < 10 else f"{total} s"
    return f"{total // 60} min {total % 60:02d} s"


def render(summary: dict[str, Any]) -> str:
    calls = summary["model_calls"]
    per_call = (
        f"{summary['input_tokens'] // calls:,} in / {summary['output_tokens'] // calls:,} out" if calls else "n/a"
    )
    share = f"{summary['agent'] / summary['diagnoses']:.0%}" if summary["diagnoses"] else "n/a"
    rows = [
        ("Crashes captured", f"{summary['crashes']}"),
        ("Status breakdown", ", ".join(f"{k} {v}" for k, v in summary["by_status"].items()) or "n/a"),
        ("Blocked by Layer 2 (PII)", f"{summary['pii_blocked']}"),
        ("Diagnoses by the Bedrock agent", f"{summary['agent']} of {summary['diagnoses']} ({share})"),
        ("Agent diagnoses with KB citations", f"{summary['agent_with_citations']}"),
        ("Crash-storm reuse (no model call)", f"{summary['reused']}"),
        ("Model calls", f"{calls} ({', '.join(summary['model_ids']) or 'n/a'})"),
        (
            "Diagnosis latency p50 / p90",
            f"{_duration(summary['diagnosis_p50_s'])} / {_duration(summary['diagnosis_p90_s'])}",
        ),
        ("Tokens per model call (mean)", per_call),
        ("Tokens total", f"{summary['input_tokens']:,} in / {summary['output_tokens']:,} out"),
        ("Resolved with a passing replay", f"{summary['resolved']}"),
        (
            "Crash → verified fix (median / fastest)",
            f"{_duration(summary['ttr_median_s'])} / {_duration(summary['ttr_fastest_s'])}",
        ),
    ]
    lines = ["| Measure | Value |", "|---|---|", *(f"| {k} | {v} |" for k, v in rows)]
    return "\n".join(lines) + "\n"
