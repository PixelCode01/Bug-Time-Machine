"""Compare real loopback quotes with a separately maintained store policy."""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from itertools import product
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

from btm_cli.main import expectation_bytes, verified_bundle
from btm_cli.replay_runner import replay
from shared.models import CrashSnapshot, PriceEvidence
from shared.promotion import approved_receipt

SKUS = ("TSHIRT-BLK-M", "MUG-STEEL", "HOODIE-GRY-L")
COUPONS = ("WINTER10", "NEWYEAR15")
SOURCE = Path(__file__).resolve().with_name("winter10-snapshot.json")


def variant(source: CrashSnapshot, counts: tuple[int, int, int], coupon: str) -> CrashSnapshot:
    snap = source.model_copy(deep=True)
    body = snap.request.body
    if not isinstance(body, dict):
        raise ValueError("Expected a captured checkout")
    body["items"] = [{"sku": sku, "qty": n} for sku, n in zip(SKUS, counts, strict=True) if n]
    body["coupon_code"] = coupon
    return snap


def measure(snap: CrashSnapshot, approved: PriceEvidence, port: str) -> dict[str, Any]:
    outcome = replay(snap, f"http://127.0.0.1:{port}", expected_status=200, expected_fields=approved.prices())
    if outcome.status != 200:
        raise ValueError(f"Expected a receipt, got HTTP {outcome.status}")
    response = json.loads(outcome.response_text)
    observed = {k: response[k] for k in approved.prices()}
    if not all(isinstance(v, str) for v in observed.values()):
        raise ValueError("Invalid receipt")
    return {
        "status": outcome.status,
        "actual": observed,
        "verified": outcome.passed,
        "difference": str(Decimal(observed["total"]) - Decimal(approved.total)),
    }


def save_case(work: Path, snap: CrashSnapshot, approved: PriceEvidence, name: str) -> None:
    # A derived cart gets a separate local ID, never the AWS incident identity.
    case = snap.model_copy(
        update={"crash_id": snap.crash_id[:-8] + ("00000006" if name == "newyear15" else "00000007")}
    )
    folder = work / ("cases" if name == "newyear15" else "hoodie-cases")
    folder.mkdir(exist_ok=True)
    path = folder / (case.crash_id + ".json")
    raw = case.model_dump_json().encode()
    path.write_bytes(raw)
    verified_bundle(path)
    checks = expectation_bytes(raw, 200, approved.prices())
    path.with_suffix(".expect").write_bytes(checks)
    with ZipFile(work / f"{name}.zip", "w", ZIP_DEFLATED) as z:
        z.writestr("cases/" + path.name, raw)
        z.writestr("cases/" + path.with_suffix(".expect").name, checks)
        z.writestr(
            "README.txt",
            "Synthetic checkout cart derived from the scrubbed winter fixture. No AWS incident.\n"
            "Use a disposable loopback checkout. From the project after make install, run\n"
            ".venv/bin/btm regress --bundle-dir /path/to/extracted/cases --require-expectations "
            "--target http://127.0.0.1:8000\n"
            "For make sale-check, set BTM_CASE_DIR (mug) or BTM_HOODIE_DIR (hoodie) to that cases directory.\n",
        )


def compare(work: Path, suite: str, carts: list[tuple[int, int, int, str]], a_port: str, b_port: str) -> dict[str, Any]:
    source = verified_bundle(SOURCE)
    rows: list[dict[str, Any]] = []
    for shirt, mug, hoodie, coupon in carts:
        counts = (shirt, mug, hoodie)
        snap = variant(source, counts, coupon)
        expected = approved_receipt(snap)
        if expected is None:
            raise ValueError("Price unverified")
        rows.append(
            {
                "id": f"{coupon}-{shirt}{mug}{hoodie}",
                "counts": counts,
                "coupon": coupon,
                "policy": expected.version,
                "expected": expected.prices(),
                "A": measure(snap, expected, a_port),
                "B": measure(snap, expected, b_port),
            }
        )
    if not rows or len({row["id"] for row in rows}) != len(carts):
        raise RuntimeError("Incomplete or duplicate matrix")
    summary = {}
    for build in ("A", "B"):
        ok = sum(row[build]["verified"] for row in rows)
        n = len(rows)
        summary[build] = {"http": n, "verified": ok, "mismatches": n - ok, "unverified": 0}
        print(f"Build {build}   HTTP 200: {n}/{n}   Verified: {ok}/{n}   Mismatches: {n - ok}")
    report = {"suite": suite, "summary": summary, "cases": rows}
    (work / f"{suite}.json").write_text(json.dumps(report, separators=(",", ":")) + "\n")
    return report


def boundaries(work: Path, a_port: str, b_port: str) -> None:
    source = verified_bundle(SOURCE)
    observations = []
    for counts, coupon in product([(1, 0, 0), (0, 0, 10), (1, 0, 10), (10, 1, 1), (10, 10, 10)], COUPONS):
        for reverse in (False, True) if sum(bool(n) for n in counts) > 1 else (False,):
            snap = variant(source, counts, coupon)
            body = snap.request.body
            if not isinstance(body, dict) or not isinstance(body["items"], list):
                raise ValueError("Missing body")
            if reverse:
                body["items"].reverse()
            approved = approved_receipt(snap)
            if approved is None:
                raise ValueError("Unexpected rejection")
            a, b = measure(snap, approved, a_port), measure(snap, approved, b_port)
            observations.append(dict(items=body["items"], coupon=coupon, expected=approved.prices(), A=a, B=b))
            if not b["verified"]:
                raise ValueError("Baseline B failed boundary check")
    rejected = []
    invalid: list[tuple[str, str | int]] = [
        ("currency", "USD"),
        ("coupon_code", "INVALID"),
        ("qty", 0),
        ("qty", 11),
        ("qty", True),
    ]
    for key, value in invalid:
        snap = variant(source, (1, 0, 0), "WINTER10")
        body = snap.request.body
        if not isinstance(body, dict) or not isinstance(body["items"], list):
            raise ValueError("Missing body")
        target = body["items"][0] if key == "qty" else body
        if not isinstance(target, dict):
            raise ValueError("Missing item")
        target[key] = value
        if approved_receipt(snap) is not None:
            raise ValueError("Policy accepted invalid data")
        rejected.append({key: value})
    print(f"Boundary checks: {len(observations)} receipts per build and {len(rejected)} policy rejections")
    (work / "boundaries.json").write_text(json.dumps(dict(receipts=observations, policy_rejections=rejected), indent=2))


def check(work: Path, even: str, up: str, changed: str) -> None:
    carts = list(product(range(5), range(1, 6), range(2), COUPONS))
    original = compare(work, "matrix", carts, even, up)
    print("One hoodie · changed B applies GST before discount")
    control = compare(work, "hoodie", [(0, 0, 1, "WINTER10")], even, changed)
    first = original["cases"][1]
    test = control["cases"][0]
    if (
        original["summary"]["A"]["verified"] != 85
        or original["summary"]["B"]["verified"] != 100
        or first["A"]["verified"]
        or not test["A"]["verified"]
        or test["B"]["difference"] != "26.98"
    ):
        raise RuntimeError("Unexpected results for demo controls")
    print("Changed B overcharge INR", test["B"]["difference"])
    for row, name in [(first, "newyear15"), (test, "hoodie")]:
        snap = variant(verified_bundle(SOURCE), row["counts"], row["coupon"])
        expected = approved_receipt(snap)
        if expected is None:
            raise ValueError("Missing approval")
        save_case(work, snap, expected, name)
    boundaries(work, even, up)


if __name__ == "__main__":
    check(Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4])
