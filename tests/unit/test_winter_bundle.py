"""Prevent drift between the store, incident viewer and downloadable replay."""

import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

from shared.constants import SNAPSHOT_MAX_BYTES
from shared.detector import verify_snapshot_bytes

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "dashboard/demo"


def test_checkout_download_matches_recorded_incident() -> None:
    recordings = json.loads((DEMO / "data.json").read_text())
    report = json.loads((DEMO / "sale-check.json").read_text())["control"]
    with ZipFile(DEMO / "winter10.zip") as archive:
        source = json.loads((ROOT / "scripts/winter10-snapshot.json").read_text())
        base = "cases/" + source["crash_id"]
        assert sorted(archive.namelist()) == ["README.txt", base + ".expect", base + ".json"]
        raw = archive.read(base + ".json")
        assert verify_snapshot_bytes(raw, max_bytes=SNAPSHOT_MAX_BYTES).verdict == "CLEAN"
        assert b"/home/" not in raw
        assert b"/tmp/" not in raw
        approved = json.loads(archive.read(base + ".expect"))
        assert approved["status"] == 200
        assert hashlib.sha256(raw).hexdigest() == approved["sha256"]
        assert approved["fields"] == json.loads((ROOT / "shared/winter10.json").read_text())
        assert approved["fields"] == report["expected"] == report["fixed"]
        assert json.loads(raw)["request"]["body"] == source["request"]["body"]
    checkout = recordings["scenarios"]["checkout-gst-decimal"]
    for row in [checkout, *recordings["seeds"]]:
        if row["steps"][0]["scenario_id"] != "checkout-gst-decimal":
            continue
        for request in [row["snapshot"]["request"], row["simulated_input"], source["request"]]:
            assert request["body"]["coupon_code"] == report["coupon"] == "WINTER10"
            assert request["body"]["items"] == [{"sku": "TSHIRT-BLK-M", "qty": 2}, {"sku": "MUG-STEEL", "qty": 1}]
