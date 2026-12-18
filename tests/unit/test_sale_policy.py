import json
from pathlib import Path

import pytest
import respx

from btm_cli.main import run_replay
from shared.models import CrashSnapshot
from shared.promotion import approved_receipt


def cart() -> CrashSnapshot:
    return CrashSnapshot.model_validate_json(
        (Path(__file__).parents[2] / "scripts/winter10-snapshot.json").read_bytes()
    )


def test_changed_quantity_has_its_own_price():
    snap = cart()
    snap.request.body["items"][0]["qty"] = 1
    quote = {"total": "1219.71", "gst": "186.06", "discount": "114.85", "currency": "INR"}
    assert approved_receipt(snap).prices() == quote
    target = "http://127.0.0.1:8000"
    with respx.mock() as mock:
        endpoint = mock.post(target + "/checkout")
        endpoint.respond(200, json={**quote, "total": "2298.05"})
        assert not run_replay(snap, target, 1).passed
        endpoint.respond(200, json=quote)
        assert run_replay(snap, target, 1).passed


def test_mug_rounds_half_paisa_up():
    snap = cart()
    snap.request.body.update(items=[{"sku": "MUG-STEEL", "qty": 1}], coupon_code="NEWYEAR15")
    assert approved_receipt(snap).prices() == {
        "currency": "INR",
        "total": "350.54",
        "gst": "53.47",
        "discount": "52.43",
    }


def test_unknown_offer_cannot_be_released():
    from typer import Exit

    snap = cart()
    snap.request.body["coupon_code"] = "MISSING"
    with pytest.raises(Exit) as exc:
        run_replay(snap, "http://localhost:1", 0.1)
    assert exc.value.exit_code == 1


@pytest.mark.parametrize("qty", [False, True, 0, -1, 11, 1.0, "1", None])
def test_invalid_units(qty):
    snap = cart()
    snap.request.body["items"][0]["qty"] = qty
    assert approved_receipt(snap) is None


def test_original_version_and_receipt():
    snap = cart()
    snap.request.body["items"].reverse()
    saved = json.loads((Path(__file__).parents[2] / "shared/winter10.json").read_text())
    assert approved_receipt(snap).model_dump() == {"version": "WINTER10-INR-v1", **saved}


def test_recorded_matrix_and_first_case():
    from zipfile import ZipFile

    from sale_matrix import variant

    from btm_cli.main import expectation_bytes

    demo = Path(__file__).parents[2] / "dashboard/demo"
    report = json.loads((demo / "matrix.json").read_bytes())
    rows = report["cases"]
    assert len(rows) == 100
    assert len({row["id"] for row in rows}) == 100
    source = cart()
    for row in rows:
        snap = variant(source, tuple(row["counts"]), row["coupon"])
        approval = approved_receipt(snap)
        assert approval.prices() == row["expected"]
        assert approval.version == row["policy"]
        for k in ("A", "B"):
            assert row[k]["status"] == 200
            assert row[k]["verified"] == (row[k]["actual"] == row["expected"])
    assert sum(row["A"]["verified"] for row in rows) == 85
    assert all(row["B"]["verified"] for row in rows)
    first = next(row for row in rows if not row["A"]["verified"])
    with ZipFile(demo / "newyear15.zip") as z:
        path = next(p for p in z.namelist() if p.endswith(".json"))
        raw = z.read(path)
        assert z.read(path.removesuffix(".json") + ".expect") == expectation_bytes(raw, 200, first["expected"])
        assert (
            CrashSnapshot.model_validate_json(raw).request.body
            == variant(source, tuple(first["counts"]), first["coupon"]).request.body
        )
