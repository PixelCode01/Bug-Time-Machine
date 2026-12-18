"""Compare two local builds with precise response expectations using verified bundles."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from btm_cli.main import verified_bundle
from btm_cli.replay_runner import replay
from shared.constants import SNAPSHOT_MAX_BYTES
from shared.detector import verify_snapshot_bytes

CASES: list[tuple[str, dict[str, Any], str]] = [
    (
        "Winter coupon",
        json.loads((Path(__file__).resolve().parents[1] / "shared/winter10.json").read_text()),
        "₹194.75 off · ₹2,068.25 total",
    ),
    ("Payment ping", {"challenge": "chl_4f9c2e7a1b"}, "Challenge echoed"),
    ("Festive refund", {"status": "INITIATED", "amount": "1299.00", "refund_to": "UPI"}, "₹1,299.00 via UPI"),
    ("Gift wrapping", {"sheets": 2400}, "1,200 gifts · 2,400 sheets"),
]


def check(work: Path, ports: list[str], ids: list[str]) -> int:
    checkout = verified_bundle(work / "crashes" / f"{ids[0]}.json")
    expected_checkout = CASES[0][1]
    control = replay(checkout, f"http://127.0.0.1:{ports[4]}", expected_status=200, expected_fields=expected_checkout)
    if control.status != 200 or control.verdict != "MISMATCH":
        raise RuntimeError("The incorrect discount must return 200 and fail the response check")
    quote = json.loads(control.response_text)
    if quote["discount"] != "0.00" or quote["currency"] != "INR":
        raise RuntimeError("Unexpected control quote")
    difference = Decimal(quote["total"]) - Decimal(expected_checkout["total"])
    if difference <= 0:
        raise RuntimeError("The control must expose an overcharge")
    print(f"Coupon bypass      HTTP {control.status}  {control.verdict}  ₹{difference} too high")
    comparison = {
        "coupon": "WINTER10",
        "status": control.status,
        "verdict": control.verdict,
        "discount": quote["discount"],
        "total": quote["total"],
        "gst": quote["gst"],
        "expected": expected_checkout,
        "overcharge": str(difference),
    }
    rows = []
    candidate: dict[str, Any] = {}
    for index, ((name, expected, detail), cid) in enumerate(zip(CASES, ids, strict=True)):
        path = work / ("gifts" if index == 3 else "crashes") / f"{cid}.json"
        snapshot = verified_bundle(path)
        if index == 3:
            candidate = snapshot.model_dump(mode="json")
        offset = 2 if index == 3 else 0
        before, after = [
            replay(snapshot, f"http://127.0.0.1:{port}", expected_status=200, expected_fields=expected)
            for port in ports[offset : offset + 2]
        ]
        passed = before.status == 500 and after.passed
        rows.append(dict(name=name, before=before.status, after=after.status, detail=detail, passed=passed))
        message = detail if passed else after.mismatch or "baseline did not reproduce"
        print(f"{name:18} {before.status} → {after.status}  {'PASS' if passed else 'FAIL'}  {message}")
        if index == 0:
            comparison["fixed"] = {key: json.loads(after.response_text)[key] for key in expected_checkout}
            if not isinstance(snapshot.request.body, dict):
                raise ValueError("Missing checkout body")
            snapshot.request.body["items"] = [{"sku": "MUG-STEEL", "qty": 1}]
            snapshot.request.body["coupon_code"] = "NEWYEAR15"
            rounding = {"discount": "52.43", "total": "350.54", "currency": "INR"}
            for port, should_pass in [(ports[4], False), (ports[1], True)]:
                check_price = replay(
                    snapshot, f"http://127.0.0.1:{port}", expected_status=200, expected_fields=rounding
                )
                if check_price.status != 200 or check_price.passed != should_pass:
                    raise RuntimeError("NEWYEAR15 rounding control failed")
            print("NEWYEAR15          ₹52.43 discount · ₹350.54 total · PASS")
            comparison["newYear"] = rounding
    # Positive control: inject a synthetic leak into a valid snapshot in memory only.
    candidate["request"]["body"]["email"] = "canary@example.org"
    verdict = verify_snapshot_bytes(json.dumps(candidate).encode(), max_bytes=SNAPSHOT_MAX_BYTES)
    blocked = any(f.kind == "EMAIL" for f in verdict.findings) and verdict.verdict != "CLEAN"
    print(f"Privacy canary     {'BLOCKED' if blocked else 'FAIL'}  Synthetic email")
    report = {"control": comparison, "checked": datetime.now(UTC).isoformat(), "cases": rows, "canary_blocked": blocked}
    (work / "sale-check.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    ready = blocked and all(row["passed"] for row in rows)
    print("WINTER SALE CHECKS PASSED" if ready else "HOLD RELEASE")
    return 0 if ready else 1


if __name__ == "__main__":
    sys.exit(check(Path(sys.argv[1]), sys.argv[2:7], sys.argv[7:]))
