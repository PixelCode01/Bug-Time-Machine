#!/usr/bin/env python3
"""Offline dashboard preview: serves dashboard/ plus a local stand-in for the BTM API.

    python scripts/dashboard_preview.py            # http://127.0.0.1:8788/?api=http://127.0.0.1:8788/api

The data is real output of this codebase: the demo-trigger fixtures scrubbed by Layer 1 and
diagnosed by the deterministic fallback rules. No AWS, no model calls. Fired scenarios walk through
the pipeline statuses on successive polls, so the stage tracker can be seen moving.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT, ROOT / "lambdas"):
    sys.path.insert(0, str(extra))
os.environ.setdefault("POWERTOOLS_TRACE_DISABLED", "true")
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "BugTimeMachine")

from diagnose_agent.fallback import fallback_diagnosis  # noqa: E402
from shared.constants import DiagnosisSource  # noqa: E402
from shared.edits import render_edits  # noqa: E402
from shared.ids import fingerprint, new_crash_id, utc_now_iso  # noqa: E402
from shared.models import CrashReport, CrashSnapshot  # noqa: E402
from shared.scrubber import scrub_report  # noqa: E402

FIXTURES = ROOT / "lambdas" / "ingest" / "fixtures"
DASHBOARD = ROOT / "dashboard"
FLOW = ["CAPTURED", "PII_VERIFIED", "DIAGNOSED", "AWAITING_FIX"]
BLOCKED_FLOW = ["CAPTURED", "PII_BLOCKED"]
ACTORS = {
    "CAPTURED": "btm-ingest",
    "PII_VERIFIED": "btm-verify-pii",
    "PII_BLOCKED": "stepfunctions",
    "DIAGNOSED": "btm-diagnose-agent",
    "AWAITING_FIX": "btm-ingest",
    "RESOLVED": "btm-sync-postmortem",
}
# Time after capture at which each status was reached on the live stack (Dec 17 rehearsal: checked +0.7 s,
# diagnosed +0.7 s, parked +0.8 s; resolved ~12 s later, once the fix was replayed).
STEP_OFFSETS_S = {
    "CAPTURED": 0.0,
    "PII_VERIFIED": 0.7,
    "PII_BLOCKED": 0.9,
    "DIAGNOSED": 1.4,
    "AWAITING_FIX": 1.5,
    "RESOLVED": 12.0,
}
ROUTE_RE = re.compile(r"^/api/crashes/(crs_\d{8}T\d{6}Z_[0-9a-f]{8})(/payload)?$")


class PreviewStore:
    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        self.snapshots: dict[str, dict[str, Any]] = {}

    def add(self, scenario: str, final: str, minutes_ago: int, *, animate: bool) -> dict[str, Any]:
        raw = json.loads((FIXTURES / f"{scenario}.json").read_text("utf-8"))
        raw["captured_at"] = utc_now_iso()
        raw["scenario_id"] = scenario
        if scenario == "checkout-gst-decimal":
            cart = json.loads((ROOT / "scripts/winter10-snapshot.json").read_text())["request"]["body"]
            for field in ("items", "coupon_code"):
                raw["request"]["body"][field] = cart[field]
        simulated = copy.deepcopy(raw["request"])
        report = CrashReport.model_validate(raw if scenario == "pii-canary" else scrub_report(raw))
        created = datetime.now(UTC) - timedelta(minutes=minutes_ago)
        crash_id = new_crash_id(created)
        snapshot = CrashSnapshot(
            **report.model_dump(),
            crash_id=crash_id,
            ingested_at=utc_now_iso(created),
            fingerprint=fingerprint(report.exception.type, report.exception.frames),
        )
        full = BLOCKED_FLOW if final == "PII_BLOCKED" else [*FLOW, "RESOLVED"]
        flow = full[: full.index(final) + 1]
        record: dict[str, Any] = {
            "crash_id": crash_id,
            "created_at": snapshot.ingested_at,
            "updated_at": snapshot.ingested_at,
            "service_name": report.service.name,
            "route": f"{report.request.method} {report.request.route_template}",
            "exception_type": report.exception.type,
            "exception_message": report.exception.message,
            "fingerprint": snapshot.fingerprint,
            "git_sha": report.service.git_sha,
            "scenario_id": scenario,
            "preview": True,
            "_flow": flow,
            "_step": 0 if animate else len(flow) - 1,
            "_simulated_input": simulated,
        }
        if final != "PII_BLOCKED":
            self.snapshots[crash_id] = snapshot.model_dump(mode="json")
            record["_diagnosis"] = self._diagnosis(snapshot)
        if final == "RESOLVED":
            record["resolution"] = {
                "fix_commit": "a1b2c3d",
                "fix_summary": "Strip ₹ and commas before Decimal()",
                "accepted_at": utc_now_iso(created + timedelta(minutes=4, seconds=12)),
            }
            record["postmortem_s3_uri"] = f"s3://preview-kb-docs/postmortems/{crash_id}.md"
        self.records[crash_id] = record
        return record

    @staticmethod
    def _diagnosis(snapshot: CrashSnapshot) -> dict[str, Any]:
        diagnosis = fallback_diagnosis(snapshot)
        return {
            **diagnosis.model_dump(mode="json"),
            "schema_version": "1.0",
            "crash_id": snapshot.crash_id,
            "diagnosis_source": DiagnosisSource.FALLBACK_RULES.value,
            "fix_edits_source": "RULES" if diagnosis.fix_edits else None,
            "fix_patch": render_edits(diagnosis.fix_edits, snapshot.exception.frames),
            "citations": [],
            "prior_incidents": [],
            "replay_command": f"btm replay {snapshot.crash_id} --target http://localhost:8000",
            "model_id": None,
            "kb_min_score": 0.4,
            "latency_ms": 3,
            "usage": None,
            "agent_error": "preview (no Bedrock call)",
            "reused_from": None,
        }

    def view(self, crash_id: str, *, advance: bool) -> dict[str, Any]:
        record = self.records[crash_id]
        if advance and record["_step"] < len(record["_flow"]) - 1:
            record["_step"] += 1
        status = record["_flow"][record["_step"]]
        start = datetime.fromisoformat(record["created_at"].replace("Z", "+00:00"))
        history = [
            {"status": s, "at": utc_now_iso(start + timedelta(seconds=STEP_OFFSETS_S[s])), "actor": ACTORS[s]}
            for i, s in enumerate(record["_flow"][: record["_step"] + 1])
        ]
        out = {k: v for k, v in record.items() if not k.startswith("_")}
        out["simulated_input"] = record["_simulated_input"]
        out.update(
            status=status, history=history, updated_at=history[-1]["at"], has_task_token=status == "AWAITING_FIX"
        )
        out["pii_verdict"] = "BLOCKED" if status == "PII_BLOCKED" else ("CLEAN" if record["_step"] >= 1 else None)
        if status in ("DIAGNOSED", "AWAITING_FIX", "RESOLVED"):
            out["diagnosis"] = record["_diagnosis"]
            out["diagnosis_source"] = "FALLBACK_RULES"
        return out


def make_handler(store: PreviewStore) -> type[SimpleHTTPRequestHandler]:
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, directory=str(DASHBOARD), **kwargs)

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json; charset=utf-8")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _error(self, status: HTTPStatus, code: str, message: str) -> None:
            self._json(status, {"error": {"code": code, "message": message, "request_id": "preview"}})

        def do_GET(self) -> None:
            path, _, query = self.path.partition("?")
            if path == "/api/crashes":
                wanted = parse_qs(query).get("status", [None])[0]
                items = sorted(
                    (
                        view
                        for view in (store.view(cid, advance=False) for cid in store.records)
                        if wanted is None or view["status"] == wanted
                    ),
                    key=lambda r: r["created_at"],
                    reverse=True,
                )
                keys = (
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
                self._json(200, {"items": [{k: i.get(k) for k in keys} for i in items], "next_token": None})
                return
            match = ROUTE_RE.match(path)
            if match and match.group(1) in store.records:
                crash_id = match.group(1)
                if not match.group(2):
                    self._json(200, store.view(crash_id, advance=True))
                    return
                status = store.view(crash_id, advance=False)["status"]
                if status == "PII_BLOCKED":
                    self._error(HTTPStatus.GONE, "PAYLOAD_DELETED", "payload was blocked and deleted")
                elif status == "CAPTURED":
                    self._error(HTTPStatus.CONFLICT, "PAYLOAD_NOT_VERIFIED", "not verified yet")
                else:
                    self._json(200, store.snapshots[crash_id])
                return
            if path.startswith("/api/"):
                self._error(HTTPStatus.NOT_FOUND, "CRASH_NOT_FOUND", "no crash with that id")
                return
            super().do_GET()

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path.startswith("/api/demo/trigger/"):
                scenario = path.rsplit("/", 1)[1]
                if not (FIXTURES / f"{scenario}.json").exists():
                    self._error(HTTPStatus.NOT_FOUND, "UNKNOWN_SCENARIO", "unknown scenario id")
                    return
                final = "PII_BLOCKED" if scenario == "pii-canary" else "AWAITING_FIX"
                record = store.add(scenario, final, 0, animate=True)
                self._json(
                    202,
                    {
                        "crash_id": record["crash_id"],
                        "status": "CAPTURED",
                        "scenario_id": scenario,
                        "simulated_input": record["_simulated_input"],
                    },
                )
                return
            self._error(HTTPStatus.METHOD_NOT_ALLOWED, "READ_ONLY_PREVIEW", "resolve with the real API")

    return Handler


def seeded_store() -> PreviewStore:
    store = PreviewStore()
    store.add("refund-rupee-string", "RESOLVED", 42, animate=False)
    store.add("pii-canary", "PII_BLOCKED", 18, animate=False)
    store.add("payment-webhook-unsigned-ping", "DIAGNOSED", 9, animate=False)
    store.add("checkout-gst-decimal", "AWAITING_FIX", 3, animate=False)
    return store


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8788)
    args = parser.parse_args()
    store = seeded_store()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(store))
    base = f"http://127.0.0.1:{args.port}"
    newest = max(store.records.values(), key=lambda r: r["created_at"])["crash_id"]
    print(f"dashboard preview: {base}/?api={base}/api&crash={newest}#token=preview  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
