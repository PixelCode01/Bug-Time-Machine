#!/usr/bin/env python3
"""Record the dashboard's no-AWS demo data: dashboard/demo/data.json.

    python scripts/build_demo_data.py

The data comes from the same code paths as `make preview`: the demo-trigger fixtures scrubbed by Layer 1
and diagnosed by the deterministic fallback rules. For every crash it stores the API views the dashboard
would see at each pipeline step, so `dashboard/?demo` can replay them in the browser with no backend at all
(and be hosted as static files, e.g. on GitHub Pages). Diagnoses are rule-based and labelled as such.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

import typer

from btm_cli.main import app

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from dashboard_preview import PreviewStore  # noqa: E402

OUT = ROOT / "dashboard" / "demo" / "data.json"
LIST_KEYS = (
    "crash_id",
    "status",
    "created_at",
    "updated_at",
    "service_name",
    "route",
    "exception_type",
    "diagnosis_source",
    "scenario_id",
    "fingerprint",
)
SEEDS = [
    ("refund-rupee-string", "RESOLVED", 42),
    ("pii-canary", "PII_BLOCKED", 18),
    ("payment-webhook-unsigned-ping", "AWAITING_FIX", 9),
    ("checkout-gst-decimal", "AWAITING_FIX", 3),
]
SCENARIOS = {
    "checkout-gst-decimal": "AWAITING_FIX",
    "payment-webhook-unsigned-ping": "AWAITING_FIX",
    "refund-rupee-string": "AWAITING_FIX",
    "pii-canary": "PII_BLOCKED",
}


def record(store: PreviewStore, scenario: str, final: str, minutes_ago: int) -> dict[str, Any]:
    crash = store.add(scenario, final, minutes_ago, animate=True)
    crash_id = crash["crash_id"]
    steps = [store.view(crash_id, advance=False)]
    while steps[-1]["status"] != final:
        steps.append(store.view(crash_id, advance=True))
    return {
        "crash_id": crash_id,
        "minutes_ago": minutes_ago,
        "steps": steps,
        "snapshot": store.snapshots.get(crash_id),
        "simulated_input": crash["_simulated_input"],
    }


def link_prior_incidents(seeds: list[dict[str, Any]], recordings: list[dict[str, Any]]) -> None:
    """Like the diagnose Lambda: a crash whose fingerprint matches a resolved crash lists it as seen before."""
    resolved = [s["steps"][-1] for s in seeds if s["steps"][-1]["status"] == "RESOLVED"]
    for recording in recordings:
        for step in recording["steps"]:
            diagnosis = step.get("diagnosis")
            if not diagnosis:
                continue
            diagnosis["prior_incidents"] = [
                {
                    "crash_id": done["crash_id"],
                    "fix_commit": done["resolution"]["fix_commit"],
                    "fix_summary": done["resolution"]["fix_summary"],
                    "resolved_at": done["resolution"]["accepted_at"],
                    "postmortem_s3_uri": done.get("postmortem_s3_uri"),
                }
                for done in resolved
                if done["fingerprint"] == step["fingerprint"] and done["crash_id"] != step["crash_id"]
            ]


def build() -> dict[str, Any]:
    store = PreviewStore()
    seeds = [record(store, s, f, m) for s, f, m in SEEDS]
    scenarios = {s: record(store, s, f, 0) for s, f in SCENARIOS.items()}
    link_prior_incidents(seeds, [*seeds, *scenarios.values()])
    return {
        "note": "Recorded demo data: scrubbed fixtures with rule-based diagnoses. No AWS involved.",
        "list_keys": list(LIST_KEYS),
        "seeds": seeds,
        "scenarios": scenarios,
    }


def write_bundle() -> None:
    """Package only the reviewed synthetic checkout and CLI-approved checks."""
    source = ROOT / "scripts/winter10-snapshot.json"
    cid = json.loads(source.read_text())["crash_id"]
    fields = (ROOT / "shared/winter10.json").read_text()
    with tempfile.TemporaryDirectory() as folder:
        typer.main.get_command(app).main(
            args=[
                "pin",
                cid,
                "--from-bundle",
                str(source),
                "--dir",
                folder,
                "--expect-status",
                "200",
                "--expect-json",
                fields,
            ],
            standalone_mode=False,
        )
        with ZipFile(OUT.with_name("winter10.zip"), "w", ZIP_DEFLATED) as archive:
            for suffix in (".json", ".expect"):
                path = Path(folder) / (cid + suffix)
                archive.write(path, "cases/" + path.name)
            archive.writestr(
                "README.txt",
                (
                    "WINTER10 | Scrubbed synthetic checkout. Local sandbox only.\n"
                    "Requires Bug Time Machine (make install in the project).\n"
                    "Start a compatible FastAPI candidate on loopback with POST /checkout.\n"
                    "From the extracted directory, with the project environment activated, run\n\n"
                    "btm regress --bundle-dir cases --require-expectations --target http://127.0.0.1:8000\n\n"
                    "Exit 0 means verified. Exit 1 means failed or refused. Inspect other errors separately.\n"
                    "Expected HTTP 200 and " + fields + "\n"
                    "The snapshot uses a fixed ID and omits machine-specific traceback paths.\n"
                ),
            )


def main() -> int:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    write_bundle()
    OUT.write_text(json.dumps(build(), ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)} ({OUT.stat().st_size // 1024} KiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
