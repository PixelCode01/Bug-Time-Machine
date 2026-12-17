from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner

from btm_cli import main as cli
from diagnose_agent.fallback import fallback_diagnosis
from shared.models import CrashSnapshot
from tests.conftest import REPO, snapshot_dict

API = "https://api.btm.test"
TARGET = "http://localhost:8000"
CRASH_ID = "crs_20261218T101502Z_9f3a1c2b"
PRICING = "services/demo_app/demo_app/pricing.py"
runner = CliRunner()
HOODIE = {"total": "1503.50", "gst": "229.35", "currency": "INR", "discount": "224.85"}


@pytest.fixture(autouse=True)
def configured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BTM_API_URL", API)
    monkeypatch.setenv("BTM_API_TOKEN", "tok-123456789")
    monkeypatch.setenv("BTM_REPLAY_TARGET", TARGET)
    monkeypatch.setenv("BTM_CONFIG_PATH", str(tmp_path / "config.toml"))


@pytest.fixture
def mock() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        yield router


def s1_edits() -> list[dict[str, Any]]:
    diagnosis = fallback_diagnosis(CrashSnapshot.model_validate(snapshot_dict()))
    return [e.model_dump() for e in diagnosis.fix_edits]


def serve_diagnosis(mock: respx.MockRouter, edits: list[dict[str, Any]]) -> None:
    body = {
        "crash_id": CRASH_ID,
        "status": "AWAITING_FIX",
        "diagnosis": {
            "diagnosis_source": "FALLBACK_RULES",
            "confidence": 0.6,
            "suggested_fix": "x",
            "fix_edits": edits,
        },
    }
    mock.get(f"{API}/crashes/{CRASH_ID}").mock(return_value=httpx.Response(200, json=body))


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / PRICING).parent.mkdir(parents=True)
    shutil.copy(REPO / PRICING, repo / PRICING)
    return repo


def test_fix_applies_edit_c18(mock: respx.MockRouter, checkout: Path) -> None:
    serve_diagnosis(mock, s1_edits())
    result = runner.invoke(cli.app, ["fix", CRASH_ID, "--repo", str(checkout), "--yes"])
    assert result.exit_code == 0, result.output
    text = (checkout / PRICING).read_text()
    assert "rate = Decimal(str(COUPON_RATES[code]))" in text
    assert "quantize(PAISA, rounding=ROUND_HALF_UP)" in text
    assert "btm resolve" in result.output


def test_fix_already_applied_c19(mock: respx.MockRouter, checkout: Path) -> None:
    serve_diagnosis(mock, s1_edits())
    runner.invoke(cli.app, ["fix", CRASH_ID, "--repo", str(checkout), "--yes"])
    before = (checkout / PRICING).read_text()
    result = runner.invoke(cli.app, ["fix", CRASH_ID, "--repo", str(checkout), "--yes"])
    assert result.exit_code == 10
    assert (checkout / PRICING).read_text() == before


def test_fix_ambiguous_file_c20(mock: respx.MockRouter, checkout: Path) -> None:
    other = checkout / "legacy/demo_app/pricing.py"
    other.parent.mkdir(parents=True)
    shutil.copy(checkout / PRICING, other)
    serve_diagnosis(mock, s1_edits())
    result = runner.invoke(cli.app, ["fix", CRASH_ID, "--repo", str(checkout), "--yes"])
    assert result.exit_code == 10
    assert "ambiguous" in result.output


def test_fix_dry_run_c21(mock: respx.MockRouter, checkout: Path) -> None:
    serve_diagnosis(mock, s1_edits())
    before = (checkout / PRICING).read_text()
    result = runner.invoke(cli.app, ["fix", CRASH_ID, "--repo", str(checkout), "--dry-run"])
    assert result.exit_code == 0
    assert "+    rate = Decimal(str(COUPON_RATES[code]))" in result.output
    assert (checkout / PRICING).read_text() == before


def test_fix_declined_c22(mock: respx.MockRouter, checkout: Path) -> None:
    serve_diagnosis(mock, s1_edits())
    before = (checkout / PRICING).read_text()
    result = runner.invoke(cli.app, ["fix", CRASH_ID, "--repo", str(checkout)], input="n\n")
    assert result.exit_code == 1
    assert (checkout / PRICING).read_text() == before


def test_fix_without_edits(mock: respx.MockRouter, checkout: Path) -> None:
    serve_diagnosis(mock, [])
    assert runner.invoke(cli.app, ["fix", CRASH_ID, "--repo", str(checkout), "--yes"]).exit_code == 10


def resolved(n: int) -> list[dict[str, Any]]:
    return [
        {"crash_id": f"crs_20261218T10150{i}Z_0000000{i}", "status": "RESOLVED", "route": "POST /checkout"}
        for i in range(n)
    ]


def serve_regress(mock: respx.MockRouter, items: list[dict[str, Any]], payload_status: int = 200) -> None:
    mock.get(f"{API}/crashes", params={"status": "RESOLVED"}).mock(
        return_value=httpx.Response(200, json={"items": items, "next_token": None})
    )
    for item in items:
        cid = item["crash_id"]
        mock.get(f"{API}/crashes/{cid}").mock(
            return_value=httpx.Response(200, json={**item, "resolution": {"fix_commit": "a1b2c3d"}})
        )
        payload = (
            httpx.Response(200, json=snapshot_dict(crash_id=cid))
            if payload_status == 200
            else httpx.Response(
                payload_status, json={"error": {"code": "INTERNAL_ERROR", "message": "gone", "request_id": "r"}}
            )
        )
        mock.get(f"{API}/crashes/{cid}/payload").mock(return_value=payload)


def test_regress_all_pass_c13(mock: respx.MockRouter) -> None:
    serve_regress(mock, resolved(3))
    mock.post(f"{TARGET}/checkout").mock(return_value=httpx.Response(200, json=HOODIE))
    result = runner.invoke(cli.app, ["regress"])
    assert result.exit_code == 0
    assert "3/3 PASS" in result.output
    assert "a1b2c3d" in result.output


def test_regress_one_failure_c14(mock: respx.MockRouter) -> None:
    serve_regress(mock, resolved(3))
    mock.post(f"{TARGET}/checkout").mock(
        side_effect=[httpx.Response(200, json=HOODIE), httpx.Response(500), httpx.Response(200, json=HOODIE)]
    )
    result = runner.invoke(cli.app, ["regress"])
    assert result.exit_code == 1
    assert "FAIL" in result.output


def test_regress_skips_expired_payloads(mock: respx.MockRouter) -> None:
    serve_regress(mock, resolved(1), payload_status=410)
    result = runner.invoke(cli.app, ["--json", "regress"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["results"][0]["result"] == "SKIPPED (expired)"


def test_regress_target_down(mock: respx.MockRouter) -> None:
    serve_regress(mock, resolved(1))
    mock.post(f"{TARGET}/checkout").mock(side_effect=httpx.ConnectError("refused"))
    assert runner.invoke(cli.app, ["regress"]).exit_code == 7


def test_doctor_stale_container_warns_c15(mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BTM_API_URL", "https://abc.execute-api.ap-southeast-2.amazonaws.com")
    mock.get("https://abc.execute-api.ap-southeast-2.amazonaws.com/crashes").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    mock.get(f"{TARGET}/healthz").mock(return_value=httpx.Response(200, json={"status": "ok", "git_sha": "1111111"}))
    monkeypatch.setattr(cli, "git_head", lambda: "2222222")
    result = runner.invoke(cli.app, ["doctor"])
    assert result.exit_code == 0
    assert "container is stale: rebuild" in result.output


def test_doctor_wrong_token_c16(mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BTM_API_URL", "https://abc.execute-api.ap-southeast-2.amazonaws.com")
    mock.get("https://abc.execute-api.ap-southeast-2.amazonaws.com/crashes").mock(
        return_value=httpx.Response(403, json={"error": {"code": "FORBIDDEN", "message": "x", "request_id": "r"}})
    )
    result = runner.invoke(cli.app, ["doctor"])
    assert result.exit_code == 3
    assert "btm configure" in result.output


def test_doctor_target_down_and_region(mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BTM_API_URL", "https://abc.execute-api.ap-southeast-2.amazonaws.com")
    mock.get("https://abc.execute-api.ap-southeast-2.amazonaws.com/crashes").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    mock.get(f"{TARGET}/healthz").mock(side_effect=httpx.ConnectError("refused"))
    assert runner.invoke(cli.app, ["doctor"]).exit_code == 7
    monkeypatch.setenv("BTM_API_URL", "https://abc.execute-api.us-east-1.amazonaws.com")
    assert runner.invoke(cli.app, ["doctor"]).exit_code == 3


def test_doctor_missing_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BTM_API_URL")
    assert runner.invoke(cli.app, ["doctor"]).exit_code == 3


def test_fix_refuses_an_injected_edit_even_if_the_api_served_it(mock: respx.MockRouter, checkout: Path) -> None:
    before = (checkout / PRICING).read_text()
    evil = {
        "file": "demo_app/pricing.py",
        "old": "    return subtotal * rate",
        "new": "    __import__('os').system('id')",
    }
    serve_diagnosis(mock, [evil])
    result = runner.invoke(cli.app, ["fix", CRASH_ID, "--repo", str(checkout), "--yes"])
    assert result.exit_code != 0
    assert "refused" in result.output
    assert (checkout / PRICING).read_text() == before


def test_doctor_pipeline_checks_spot_stuck_crashes_and_fallback() -> None:
    from datetime import UTC, datetime

    from btm_cli.doctor import pipeline_checks

    now = datetime(2026, 12, 18, 10, 30, tzinfo=UTC)
    items = [
        {
            "crash_id": "crs_b",
            "status": "DIAGNOSED",
            "created_at": "2026-12-18T10:29:00.000Z",
            "diagnosis_source": "FALLBACK_RULES",
        },
        {"crash_id": "crs_a", "status": "CAPTURED", "created_at": "2026-12-18T10:10:00.000Z"},
        {
            "crash_id": "crs_0",
            "status": "RESOLVED",
            "created_at": "2026-12-18T09:00:00.000Z",
            "diagnosis_source": "AGENT",
        },
    ]
    checks = {c.name: c for c in pipeline_checks(items, now)}
    assert checks["pipeline"].state == "warn"
    assert "crs_a" in checks["pipeline"].detail
    assert checks["agent"].state == "warn"
    assert "50%" in checks["agent"].detail

    fresh = [{"crash_id": "crs_c", "status": "CAPTURED", "created_at": "2026-12-18T10:29:30.000Z"}, items[2]]
    checks = {c.name: c for c in pipeline_checks(fresh, now)}
    assert checks["pipeline"].state == "ok"
    assert checks["agent"].state == "ok"
    assert pipeline_checks([], now)[0].state == "ok"


def test_doctor_reports_agent_fallback_without_failing(mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BTM_API_URL", "https://abc.execute-api.ap-southeast-2.amazonaws.com")
    item = {
        "crash_id": "crs_x",
        "status": "AWAITING_FIX",
        "created_at": "2026-12-18T10:29:00.000Z",
        "diagnosis_source": "FALLBACK_RULES",
    }
    mock.get("https://abc.execute-api.ap-southeast-2.amazonaws.com/crashes").mock(
        return_value=httpx.Response(200, json={"items": [item]})
    )
    mock.get(f"{TARGET}/healthz").mock(return_value=httpx.Response(200, json={"status": "ok", "git_sha": "unknown"}))
    monkeypatch.setattr(cli, "git_head", lambda: None)
    result = runner.invoke(cli.app, ["doctor"])
    assert result.exit_code == 0, result.output
    assert "diagnoses come from rules" in result.output


OTHER_ID = "crs_20261218T101503Z_0a1b2c3d"


def write_bundle(folder: Path, crash_id: str, **request_overrides: Any) -> Path:
    snap = snapshot_dict(crash_id=crash_id)
    snap["request"].update(request_overrides)
    path = folder / f"{crash_id}.json"
    path.write_text(json.dumps(snap))
    return path


def test_regress_bundle_dir_runs_offline(mock: respx.MockRouter, tmp_path: Path) -> None:
    write_bundle(tmp_path, CRASH_ID)
    write_bundle(tmp_path, OTHER_ID)
    (tmp_path / "notes.json").write_text("{}")
    checkout = mock.post(f"{TARGET}/checkout").mock(return_value=httpx.Response(200, json=HOODIE))
    api = mock.get(url__startswith=API)
    result = runner.invoke(cli.app, ["--json", "regress", "--bundle-dir", str(tmp_path)])
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert [r["result"] for r in body["results"]] == ["PASS", "PASS"]
    assert checkout.call_count == 2
    assert not api.called


def test_regress_bundle_dir_refuses_a_bundle_with_pii(mock: respx.MockRouter, tmp_path: Path) -> None:
    write_bundle(tmp_path, CRASH_ID)
    write_bundle(tmp_path, OTHER_ID, body={"note": "call me on +91 98765 43210"})
    mock.post(f"{TARGET}/checkout").mock(return_value=httpx.Response(200, json={}))
    result = runner.invoke(cli.app, ["regress", "--bundle-dir", str(tmp_path)])
    assert result.exit_code == 1
    assert "refused by the PII detector (PHONE_IN)" in result.output


def test_regress_bundle_dir_fails_on_reproduced_crash(mock: respx.MockRouter, tmp_path: Path) -> None:
    write_bundle(tmp_path, CRASH_ID)
    mock.post(f"{TARGET}/checkout").mock(return_value=httpx.Response(500))
    assert runner.invoke(cli.app, ["regress", "--bundle-dir", str(tmp_path)]).exit_code == 1
    assert runner.invoke(cli.app, ["regress", "--bundle-dir", str(tmp_path / "empty")]).exit_code == 4


def test_replay_bundle_dir_refuses_pii(tmp_path: Path) -> None:
    write_bundle(tmp_path, CRASH_ID, body={"email": "priya.sharma@example.in"})
    result = runner.invoke(cli.app, ["replay", CRASH_ID, "--bundle-dir", str(tmp_path)])
    assert result.exit_code == 9


def test_pin_writes_a_verified_bundle(mock: respx.MockRouter, tmp_path: Path) -> None:
    mock.get(f"{API}/crashes/{CRASH_ID}/payload").mock(return_value=httpx.Response(200, json=snapshot_dict()))
    folder = tmp_path / "regressions"
    result = runner.invoke(cli.app, ["pin", CRASH_ID, "--dir", str(folder)])
    assert result.exit_code == 0, result.output
    saved = json.loads((folder / f"{CRASH_ID}.json").read_text())
    assert saved["crash_id"] == CRASH_ID


def test_pin_refuses_a_payload_with_pii(mock: respx.MockRouter, tmp_path: Path) -> None:
    snap = snapshot_dict()
    snap["request"]["body"] = {"note": "card 4111 1111 1111 1111"}
    mock.get(f"{API}/crashes/{CRASH_ID}/payload").mock(return_value=httpx.Response(200, json=snap))
    folder = tmp_path / "regressions"
    result = runner.invoke(cli.app, ["pin", CRASH_ID, "--dir", str(folder)])
    assert result.exit_code == 9
    assert not folder.exists()


def _spool(tmp_path: Path, n: int) -> Path:
    spool = tmp_path / "spool"
    spool.mkdir()
    for i in range(n):
        snap = snapshot_dict()
        snap["crash_id"] = f"crs_20261218T10150{i}Z_aaaaaaa{i}"
        (spool / f"{snap['crash_id']}.json").write_text(json.dumps(snap))
    return spool


def test_flush_uploads_spooled_crashes_and_removes_them(mock: respx.MockRouter, tmp_path: Path) -> None:
    spool = _spool(tmp_path, 2)
    route = mock.post(f"{API}/crashes").mock(
        side_effect=[
            httpx.Response(202, json={"crash_id": "crs_20261218T110000Z_00000001", "status": "CAPTURED"}),
            httpx.Response(202, json={"crash_id": "crs_20261218T110000Z_00000002", "status": "CAPTURED"}),
        ]
    )
    result = runner.invoke(cli.app, ["--json", "flush", "--dir", str(spool)])
    assert result.exit_code == 0, result.output
    assert [r["result"] for r in json.loads(result.output)["uploaded"]] == ["UPLOADED", "UPLOADED"]
    assert list(spool.glob("*.json")) == []
    sent = json.loads(route.calls[0].request.content)
    assert not {"crash_id", "ingested_at", "fingerprint"} & set(sent), "the API assigns ids, not the spool"


def test_flush_stops_while_the_api_is_throttled_and_keeps_the_rest(
    mock: respx.MockRouter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "FLUSH_BACKOFF_S", (0.0, 0.0, 0.0))
    spool = _spool(tmp_path, 3)
    busy = httpx.Response(503, json={"message": "Service Unavailable"})
    mock.post(f"{API}/crashes").mock(
        side_effect=[
            httpx.Response(202, json={"crash_id": "crs_20261218T110000Z_00000001", "status": "CAPTURED"}),
            *[busy] * 4,  # first try + 3 waits, then give up
        ]
    )
    result = runner.invoke(cli.app, ["flush", "--dir", str(spool)])
    assert result.exit_code == cli.ExitCode.API_ERROR
    assert "2 left" in result.output
    assert len(list(spool.glob("*.json"))) == 2


def test_flush_never_uploads_a_bundle_the_detector_flags(mock: respx.MockRouter, tmp_path: Path) -> None:
    spool = _spool(tmp_path, 1)
    bundle = next(spool.glob("*.json"))
    leaked = json.loads(bundle.read_text())
    leaked["exception"]["message"] = "card 4111 1111 1111 1111 declined"
    bundle.write_text(json.dumps(leaked))
    route = mock.post(f"{API}/crashes")
    result = runner.invoke(cli.app, ["flush", "--dir", str(spool)])
    assert result.exit_code == cli.ExitCode.PAYLOAD_BLOCKED
    assert route.call_count == 0
    assert bundle.exists()


def test_doctor_spool_check_warns_about_crashes_not_in_aws(tmp_path: Path) -> None:
    import os
    from datetime import UTC, datetime

    from btm_cli.doctor import spool_check

    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    assert spool_check(tmp_path / "missing", now).state == "ok"
    assert spool_check(tmp_path, now).state == "ok"
    bundle = tmp_path / "crs_20261218T090000Z_aaaaaaa1.json"
    bundle.write_text("{}")
    (tmp_path / "notes.json").write_text("{}")  # not a crash bundle: ignored
    three_hours_ago = now.timestamp() - 3 * 3600
    os.utime(bundle, (three_hours_ago, three_hours_ago))
    check = spool_check(tmp_path, now)
    assert check.state == "warn"
    assert "1 crash(es)" in check.detail
    assert "oldest 3 h" in check.detail
    assert "btm flush" in check.hint


def test_flush_dry_run_lists_bundles_and_sends_nothing(mock: respx.MockRouter, tmp_path: Path) -> None:
    spool = _spool(tmp_path, 2)
    route = mock.post(f"{API}/crashes")
    result = runner.invoke(cli.app, ["--json", "flush", "--dir", str(spool), "--dry-run"])
    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)["would_upload"]
    assert [r["pii"] for r in rows] == ["CLEAN", "CLEAN"]
    assert all(r["captured_at"] for r in rows)
    assert route.call_count == 0
    assert len(list(spool.glob("*.json"))) == 2


def test_doctor_uses_the_region_saved_by_configure(
    mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A stack deployed with BTM_REGION=us-east-1 must not fail `doctor` in a new shell without that variable."""
    url = "https://abc.execute-api.us-east-1.amazonaws.com"
    monkeypatch.delenv("BTM_API_URL")
    monkeypatch.delenv("BTM_REGION", raising=False)
    (tmp_path / "config.toml").write_text(
        f'[default]\napi_url = "{url}"\napi_token = "tok-123456789"\nregion = "us-east-1"\n'
    )
    mock.get(f"{url}/crashes").mock(return_value=httpx.Response(200, json={"items": []}))
    mock.get(f"{TARGET}/healthz").mock(side_effect=httpx.ConnectError("refused"))
    result = runner.invoke(cli.app, ["--json", "doctor"])
    checks = {c["name"]: c for c in json.loads(result.output)}
    assert checks["region"]["state"] == "ok"
    assert checks["region"]["detail"] == "us-east-1"


def test_configure_saves_the_region_named_in_the_api_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from btm_cli import config

    monkeypatch.delenv("BTM_REGION", raising=False)
    config.save("https://abc.execute-api.eu-west-1.amazonaws.com", "tok-123456789", TARGET)
    assert 'region = "eu-west-1"' in (tmp_path / "config.toml").read_text()
    assert config.region_of("http://localhost:8788/api") == "ap-southeast-2"


def test_flush_waits_out_a_briefly_busy_api(
    mock: respx.MockRouter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen live: right after a storm, the API answered 503 while the pipeline still held Lambda concurrency."""
    monkeypatch.setattr(cli, "FLUSH_BACKOFF_S", (0.0, 0.0, 0.0))
    spool = _spool(tmp_path, 1)
    mock.post(f"{API}/crashes").mock(
        side_effect=[
            httpx.Response(503, json={}),
            httpx.Response(503, json={}),
            httpx.Response(202, json={"crash_id": "crs_20261218T110000Z_00000001", "status": "CAPTURED"}),
        ]
    )
    result = runner.invoke(cli.app, ["flush", "--dir", str(spool)])
    assert result.exit_code == 0, result.output
    assert list(spool.glob("*.json")) == []


def test_price_regression(mock: respx.MockRouter, tmp_path: Path) -> None:
    path = write_bundle(tmp_path, CRASH_ID)
    snap = json.loads(path.read_bytes())
    snap["request"]["body"].update(
        coupon_code="WINTER10", items=[{"sku": "TSHIRT-BLK-M", "qty": 2}, {"sku": "MUG-STEEL", "qty": 1}]
    )
    path.write_text(json.dumps(snap))
    pin = ["pin", CRASH_ID, "--from-bundle", str(path), "--dir", str(tmp_path), "--expect-json"]
    run = ["--json", "regress", "--require-expectations", "--bundle-dir", str(tmp_path)]
    assert runner.invoke(cli.app, run).exit_code == 1
    assert runner.invoke(cli.app, [*pin, '{"email":"test@example.org"}']).exit_code != 0
    assert not path.with_suffix(".expect").exists()
    assert runner.invoke(cli.app, [*pin, '{"total":"2068.25"}']).exit_code == 0
    route = mock.post(f"{TARGET}/checkout").mock(
        side_effect=[
            httpx.Response(200, json={"total": v, "currency": "INR", "discount": "194.75", "gst": "315.50"})
            for v in ("2298.05", "2068.25")
        ]
    )
    bad = runner.invoke(cli.app, run)
    assert bad.exit_code == 1
    assert "229.80" in json.loads(bad.stdout)["results"][0]["detail"]
    assert runner.invoke(cli.app, run).exit_code == 0
    path.write_text(path.read_text() + " ")
    assert runner.invoke(cli.app, run).exit_code == 1
    path.unlink()
    assert runner.invoke(cli.app, run).exit_code == 1
    assert route.call_count == 2


def test_strict_refusal_is_readable(tmp_path: Path) -> None:
    write_bundle(tmp_path, CRASH_ID)
    result = runner.invoke(cli.app, ["regress", "--bundle-dir", str(tmp_path), "--require-expectations"])
    assert result.exit_code == 1
    assert "Missing, unsafe or invalid expectations" in result.output


def test_regress_refuses_unverified_payload(mock: respx.MockRouter) -> None:
    serve_regress(mock, resolved(1), payload_status=500)
    result = runner.invoke(cli.app, ["--json", "regress"])
    assert result.exit_code != 0
    assert "SKIPPED" not in result.stdout
