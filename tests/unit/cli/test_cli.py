from __future__ import annotations

import json
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner

from btm_cli import main as cli
from tests.conftest import snapshot_dict

API = "https://api.btm.test"
TARGET = "http://localhost:8000"
CRASH_ID = "crs_20261218T101502Z_9f3a1c2b"
runner = CliRunner()
HOODIE = {"total": "1503.50", "gst": "229.35", "currency": "INR", "discount": "224.85"}


@pytest.fixture(autouse=True)
def configured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BTM_API_URL", API)
    monkeypatch.setenv("BTM_API_TOKEN", "tok-123456789")
    monkeypatch.setenv("BTM_REPLAY_TARGET", TARGET)
    monkeypatch.setenv("BTM_CONFIG_PATH", str(tmp_path / "config.toml"))
    monkeypatch.setattr(cli, "POLL_INTERVAL_S", 0.01)


@pytest.fixture
def mock() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        yield router


def run(*args: str) -> Any:
    return runner.invoke(cli.app, list(args))


def error(status: int, code: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": code.lower(), "request_id": "r"}})


def crash(status: str = "AWAITING_FIX", **extra: Any) -> dict[str, Any]:
    return {
        "crash_id": CRASH_ID,
        "status": status,
        "route": "POST /checkout",
        "exception_type": "TypeError",
        "created_at": "2026-12-18T10:15:02.311Z",
        "history": [{"status": "CAPTURED", "at": "2026-12-18T10:15:02.311Z", "actor": "btm-ingest"}],
        **extra,
    }


def test_list_c01(mock: respx.MockRouter) -> None:
    items = [
        crash("AWAITING_FIX", diagnosis_source="AGENT"),
        crash("PII_BLOCKED", crash_id="crs_20261218T101503Z_00000001"),
    ]
    route = mock.get(f"{API}/crashes").mock(return_value=httpx.Response(200, json={"items": items, "next_token": None}))
    result = run("list")
    assert result.exit_code == 0
    assert CRASH_ID in result.output
    assert "crs_20261218T101503Z_00000001" in result.output
    assert "2 crashes · region ap-southeast-2" in result.output
    assert route.calls.last.request.headers["x-btm-token"] == "tok-123456789"


def test_inspect_not_found_c02(mock: respx.MockRouter) -> None:
    mock.get(f"{API}/crashes/{CRASH_ID}").mock(return_value=error(404, "CRASH_NOT_FOUND"))
    assert run("inspect", CRASH_ID).exit_code == 4


def test_missing_config_c03(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BTM_API_URL")
    monkeypatch.delenv("BTM_API_TOKEN")
    result = run("list")
    assert result.exit_code == 3
    assert "btm configure" in result.output


def payload_route(mock: respx.MockRouter, response: httpx.Response | None = None) -> respx.Route:
    return mock.get(f"{API}/crashes/{CRASH_ID}/payload").mock(
        return_value=response or httpx.Response(200, json=snapshot_dict())
    )


def test_replay_reproduced_exit_1_c04(mock: respx.MockRouter) -> None:
    payload_route(mock)
    mock.post(f"{TARGET}/checkout").mock(return_value=httpx.Response(500, json={"error": "internal_error"}))
    result = run("replay", CRASH_ID)
    assert result.exit_code == 1
    assert "REPRODUCED" in result.output
    assert "captured 500 → replay 500" in result.output
    assert f"Next: btm fix {CRASH_ID}" in result.output
    assert run("replay", CRASH_ID, "--expect-failure").exit_code == 0


def test_replay_passing_exit_0(mock: respx.MockRouter) -> None:
    payload_route(mock)
    mock.post(f"{TARGET}/checkout").mock(return_value=httpx.Response(200, json=HOODIE))
    result = run("replay", CRASH_ID)
    assert result.exit_code == 0
    assert "PASSING" in result.output
    assert "replay.user@example.com" in result.output
    assert f"Next: btm resolve {CRASH_ID}" in result.output


@pytest.mark.parametrize(
    ("status", "code", "exit_code"),
    [(410, "PAYLOAD_DELETED", 9), (409, "PAYLOAD_NOT_VERIFIED", 5), (500, "INTERNAL_ERROR", 6), (403, "FORBIDDEN", 3)],
    ids=["C05", "C06", "C12", "auth"],
)
def test_replay_payload_errors(mock: respx.MockRouter, status: int, code: str, exit_code: int) -> None:
    payload_route(mock, error(status, code))
    assert run("replay", CRASH_ID).exit_code == exit_code


def test_replay_target_down_c07(mock: respx.MockRouter) -> None:
    payload_route(mock)
    mock.post(f"{TARGET}/checkout").mock(side_effect=httpx.ConnectError("refused"))
    result = run("replay", CRASH_ID)
    assert result.exit_code == 7
    assert "unreachable" in result.output


def test_replay_substitutes_and_marks_request_c08(mock: respx.MockRouter) -> None:
    payload_route(mock)
    target = mock.post(f"{TARGET}/checkout").mock(return_value=httpx.Response(500))
    run("replay", CRASH_ID)
    sent = target.calls.last.request
    body = json.loads(sent.content)
    assert body["customer"]["email"] == "replay.user@example.com"
    assert body["payment"]["card_number"] == "4000000000000002"
    assert body["coupon_code"] == "NEWYEAR15"
    assert sent.headers["x-btm-replay"] == "1"
    assert "authorization" not in sent.headers


def test_replay_from_local_bundle(mock: respx.MockRouter, tmp_path: Path) -> None:
    (tmp_path / f"{CRASH_ID}.json").write_text(json.dumps(snapshot_dict("refund-rupee-string")))
    target = mock.post(f"{TARGET}/orders/ORD-2026-000418/refund").mock(return_value=httpx.Response(500))
    result = run("replay", CRASH_ID, "--bundle-dir", str(tmp_path))
    assert result.exit_code == 1
    assert json.loads(target.calls.last.request.content)["amount"] == "₹1,299.00"
    assert run("replay", "crs_20261218T101502Z_00000000", "--bundle-dir", str(tmp_path)).exit_code == 4


def test_replay_json_output_c11(mock: respx.MockRouter) -> None:
    payload_route(mock)
    mock.post(f"{TARGET}/checkout").mock(return_value=httpx.Response(200, json={**HOODIE, "ok": True}))
    result = runner.invoke(cli.app, ["--json", "replay", CRASH_ID])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["verdict"] == "PASSING"
    assert data["status"] == 200


def test_bad_crash_id_is_usage_error() -> None:
    assert run("replay", "../../etc").exit_code == 2


def test_resolve_happy_path_c09(mock: respx.MockRouter) -> None:
    payload_route(mock)
    mock.post(f"{TARGET}/checkout").mock(return_value=httpx.Response(200, json=HOODIE))
    resolve = mock.post(f"{API}/crashes/{CRASH_ID}/resolve").mock(
        return_value=httpx.Response(
            202,
            json={
                "crash_id": CRASH_ID,
                "status": "AWAITING_FIX",
                "resolution_accepted": True,
                "time_to_resolve_seconds": 252,
            },
        )
    )
    mock.get(f"{API}/crashes/{CRASH_ID}").mock(
        side_effect=[
            httpx.Response(200, json=crash("AWAITING_FIX")),
            httpx.Response(200, json=crash("RESOLVED", postmortem_s3_uri="s3://kb/postmortems/x.md")),
        ]
    )
    result = run("resolve", CRASH_ID, "--summary", "Use Decimal for coupon rate", "--commit", "a1b2c3d")
    assert result.exit_code == 0, result.output
    assert "RESOLVED" in result.output
    assert "4m 12s" in result.output
    sent = json.loads(resolve.calls.last.request.content)
    assert sent["fix_commit"] == "a1b2c3d"
    assert sent["replay"]["passed"] is True
    assert sent["replay"]["before_status"] == 500
    assert sent["replay"]["after_status"] == 200


def test_resolve_refuses_failing_replay(mock: respx.MockRouter) -> None:
    payload_route(mock)
    mock.post(f"{TARGET}/checkout").mock(return_value=httpx.Response(500))
    resolve = mock.post(f"{API}/crashes/{CRASH_ID}/resolve")
    result = run("resolve", CRASH_ID, "--summary", "x", "--commit", "a1b2c3d")
    assert result.exit_code == 1
    assert resolve.calls.call_count == 0


def test_resolve_wait_timeout_c10(mock: respx.MockRouter) -> None:
    payload_route(mock)
    mock.post(f"{TARGET}/checkout").mock(return_value=httpx.Response(200, json=HOODIE))
    mock.post(f"{API}/crashes/{CRASH_ID}/resolve").mock(return_value=httpx.Response(202, json={}))
    mock.get(f"{API}/crashes/{CRASH_ID}").mock(return_value=httpx.Response(200, json=crash("AWAITING_FIX")))
    result = run("resolve", CRASH_ID, "--summary", "x", "--commit", "a1b2c3d", "--wait-timeout", "0.05")
    assert result.exit_code == 8


def test_resolve_invalid_state(mock: respx.MockRouter) -> None:
    payload_route(mock)
    mock.post(f"{TARGET}/checkout").mock(return_value=httpx.Response(200, json=HOODIE))
    mock.post(f"{API}/crashes/{CRASH_ID}/resolve").mock(return_value=error(409, "INVALID_STATE"))
    assert run("resolve", CRASH_ID, "--summary", "x", "--commit", "a1b2c3d").exit_code == 5


def test_inspect_seen_before_c17(mock: respx.MockRouter) -> None:
    diagnosis = {
        "diagnosis_source": "AGENT",
        "confidence": 0.86,
        "summary": "Coupon discount multiplies a Decimal by a float.",
        "root_cause": "float rate",
        "fix_patch": "--- a/x\n+++ b/x\n-a\n+b\n",
        "citations": [{"runbook_id": "RB-001", "score": 0.71, "s3_uri": "s3://kb/runbooks/rb-001.md"}],
        "prior_incidents": [
            {
                "crash_id": "crs_20261218T090000Z_00000001",
                "fix_commit": "7f3e9a1",
                "fix_summary": "Decimal coupon rate",
                "resolved_at": "2026-12-18T09:10:00.000Z",
                "postmortem_s3_uri": "s3://kb/postmortems/crs_20261218T090000Z_00000001.md",
            }
        ],
    }
    route = mock.get(f"{API}/crashes/{CRASH_ID}").mock(
        return_value=httpx.Response(200, json=crash(diagnosis=diagnosis))
    )
    result = run("inspect", CRASH_ID)
    assert result.exit_code == 0
    assert "Seen before" in result.output
    assert "7f3e9a1" in result.output
    assert "RB-001" in result.output
    assert route.calls.call_count == 1


def test_configure_writes_private_file(tmp_path: Path) -> None:
    result = run(
        "configure", "--api-url", "https://x.execute-api.ap-southeast-2.amazonaws.com/", "--api-token", "abcd1234wxyz"
    )
    assert result.exit_code == 0
    path = tmp_path / "config.toml"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text()
    assert 'api_url = "https://x.execute-api.ap-southeast-2.amazonaws.com"' in text
    assert "abcd1234wxyz" not in result.output


def test_config_file_used_when_env_missing(monkeypatch: pytest.MonkeyPatch, mock: respx.MockRouter) -> None:
    run("configure", "--api-url", "https://from-file.test", "--api-token", "file-token-123")
    monkeypatch.delenv("BTM_API_URL")
    monkeypatch.delenv("BTM_API_TOKEN")
    route = mock.get("https://from-file.test/crashes").mock(return_value=httpx.Response(200, json={"items": []}))
    assert run("list").exit_code == 0
    assert route.calls.last.request.headers["x-btm-token"] == "file-token-123"


def test_trigger(mock: respx.MockRouter) -> None:
    mock.post(f"{API}/demo/trigger/pii-canary").mock(
        return_value=httpx.Response(202, json={"crash_id": CRASH_ID, "status": "CAPTURED", "simulated_input": {}})
    )
    result = runner.invoke(cli.app, ["--json", "trigger", "pii-canary"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {"crash_id": CRASH_ID, "status": "CAPTURED"}


def test_show_is_an_alias_of_inspect(mock: respx.MockRouter) -> None:
    mock.get(f"{API}/crashes/{CRASH_ID}").mock(return_value=httpx.Response(200, json=crash()))
    result = run("show", CRASH_ID)
    assert result.exit_code == 0
    assert "Next: btm replay" in result.output


def test_inspect_shows_reused_diagnosis(mock: respx.MockRouter) -> None:
    diagnosis = {"diagnosis_source": "AGENT", "confidence": 0.8, "reused_from": "crs_20261218T090000Z_0000000a"}
    mock.get(f"{API}/crashes/{CRASH_ID}").mock(return_value=httpx.Response(200, json=crash(diagnosis=diagnosis)))
    result = runner.invoke(cli.app, ["inspect", CRASH_ID], terminal_width=200)
    assert result.exit_code == 0
    assert "reused from crs_20261218T090000Z_0000000a" in result.output


@pytest.mark.parametrize(("seconds", "text"), [(42, "42s"), (252, "4m 12s"), (3600, "1h 00m"), (9000, "2h 30m")])
def test_human_duration(seconds: int, text: str) -> None:
    from btm_cli.main import human_duration

    assert human_duration(seconds) == text


def test_runbook_line_for_agent_and_fallback() -> None:
    from btm_cli.main import _runbook_line

    assert _runbook_line({"matched_runbook_uri": "s3://kb/rb-001.md", "runbook_ids": ["RB-001"]}) == (
        "s3://kb/rb-001.md (RB-001)"
    )
    assert _runbook_line({"matched_runbook_uri": None, "runbook_ids": ["RB-001", "PM-2025-031"]}).startswith(
        "RB-001, PM-2025-031 (from the matching rule"
    )
    assert _runbook_line({}) == "—"


def test_help_names_every_scenario_and_the_typical_loop() -> None:
    from shared.constants import ScenarioId

    assert "Typical loop" in runner.invoke(cli.app, ["--help"]).output
    trigger_help = runner.invoke(cli.app, ["trigger", "--help"], env={"COLUMNS": "400"}).output
    for scenario in ScenarioId:
        assert scenario.value in trigger_help


def test_list_group_collapses_identical_crashes_into_problems(mock: respx.MockRouter) -> None:
    items = [
        {
            "crash_id": f"crs_20261218T10150{i}Z_0000000{i}",
            "status": "AWAITING_FIX",
            "fingerprint": "f1",
            "route": "POST /checkout",
            "exception_type": "TypeError",
            "created_at": "2026-12-18T10:15:00.000Z",
        }
        for i in range(3)
    ] + [
        {
            "crash_id": "crs_20261218T101400Z_0000000a",
            "status": "PII_BLOCKED",
            "fingerprint": "f1",
            "route": "POST /checkout",
            "exception_type": "TypeError",
            "created_at": "2026-12-18T10:14:00.000Z",
        }
    ]
    assert [(i["crash_id"], n) for i, n in cli.group_problems(items)] == [
        ("crs_20261218T101500Z_00000000", 3),
        ("crs_20261218T101400Z_0000000a", 1),
    ]
    mock.get(f"{API}/crashes").mock(return_value=httpx.Response(200, json={"items": items}))
    result = run("list", "--group")
    assert result.exit_code == 0, result.output
    assert "4 crashes · 2 problems" in result.output
    assert "×3" in result.output


def test_not_found_errors_say_what_to_do_next(mock: respx.MockRouter) -> None:
    mock.post(f"{API}/demo/trigger/nope").mock(
        return_value=httpx.Response(404, json={"error": {"code": "UNKNOWN_SCENARIO", "message": "unknown scenario id"}})
    )
    result = run("trigger", "nope")
    assert result.exit_code == 4
    assert "checkout-gst-decimal" in result.output
    mock.get(f"{API}/crashes/{CRASH_ID}").mock(
        return_value=httpx.Response(
            404, json={"error": {"code": "CRASH_NOT_FOUND", "message": "no crash with that id"}}
        )
    )
    result = run("inspect", CRASH_ID)
    assert result.exit_code == 4
    assert "btm list" in result.output


@pytest.mark.parametrize("status", [301, 400, 401, 404, 422])
def test_mismatch_cannot_close_incident(mock: respx.MockRouter, status: int) -> None:
    payload_route(mock)
    mock.post(f"{TARGET}/checkout").mock(
        return_value=httpx.Response(status, headers={"Location": "https://example.org"})
    )
    assert run("replay", CRASH_ID).exit_code == 1
    assert run("replay", CRASH_ID, "--expect-failure").exit_code == 1
    assert run("resolve", CRASH_ID, "--summary", "fix", "--commit", "a1b2c3d").exit_code == 1


@pytest.mark.parametrize(
    "target",
    ["https://shop.example", "http://localhost@other.test", "http://127.0.0.1.example", "http://localhost:8000/path"],
)
def test_refuse_nonlocal_origin(mock: respx.MockRouter, target: str) -> None:
    payload_route(mock)
    assert run("replay", CRASH_ID, "--target", target).exit_code == 2


def test_business_assertions(mock: respx.MockRouter) -> None:
    # Exercise custom expectations on a service without the store policy.
    payload = snapshot_dict()
    payload["service"]["name"] = "another-store"
    payload_route(mock, httpx.Response(200, json=payload))
    mock.post(f"{TARGET}/checkout").mock(return_value=httpx.Response(200, json={"total": "2068.25", "ok": True}))
    assert run("replay", CRASH_ID, "--expect-json", '{"total":"2068.25"}').exit_code == 0
    assert run("replay", CRASH_ID, "--expect-json", '{"ok":1}').exit_code == 1
    assert run("replay", CRASH_ID, "--expect-status", "201").exit_code == 1
    assert run("replay", CRASH_ID, "--expect-json", "bad").exit_code == 2
    assert (
        run(
            "resolve", CRASH_ID, "--summary", "fix", "--commit", "a1b2c3d", "--expect-json", '{"total":"0.00"}'
        ).exit_code
        == 1
    )


def winter_payload(mock: respx.MockRouter) -> dict[str, str]:
    scripts = Path(__file__).resolve().parents[3] / "scripts"
    snapshot = json.loads((scripts / "winter10-snapshot.json").read_text())
    snapshot["crash_id"] = CRASH_ID
    payload_route(mock, httpx.Response(200, json=snapshot))
    return json.loads((scripts.parent / "shared/winter10.json").read_text())


def test_default_replay_rejects_overcharge(mock: respx.MockRouter) -> None:
    approved = winter_payload(mock)
    mock.post(TARGET + "/checkout").respond(200, json={**approved, "total": "2298.05"})
    result = run("replay", CRASH_ID)
    assert result.exit_code == 1
    assert "+229.80" in result.output


@pytest.mark.parametrize(
    ("field", "value"), [("total", "2068.26"), ("gst", "315.51"), ("currency", "USD"), ("discount", "0.00")]
)
def test_default_cloud_regression(mock: respx.MockRouter, field: str, value: str) -> None:
    approved = winter_payload(mock)
    mock.get(f"{API}/crashes").respond(200, json={"items": [crash("RESOLVED")]})
    mock.get(f"{API}/crashes/{CRASH_ID}").respond(
        200, json=crash("RESOLVED", price_required=True, approved_receipt={"version": "WINTER10-INR-v1", **approved})
    )
    mock.post(TARGET + "/checkout").respond(200, json={**approved, field: value})
    result = run("regress")
    assert result.exit_code == 1
    assert f"mismatch for field {field}" in result.output


def test_resolve_only_reports_approved_fields(mock: respx.MockRouter) -> None:
    approved = winter_payload(mock)
    replay = mock.post(TARGET + "/checkout")
    route = mock.post(f"{API}/crashes/{CRASH_ID}/resolve").respond(202, json={"resolution_accepted": True})
    args = ("resolve", CRASH_ID, "--summary", "Decimal", "--commit", "aabbccd", "--no-wait")
    replay.respond(200, json={**approved, "total": "2298.05"})
    assert run(*args).exit_code == 1
    assert "Conflicting override" in run(*args, "--expect-json", '{"total":"2298.05"}').output
    assert not route.called
    replay.respond(200, json={**approved, "customer": "private"})
    result = run(*args)
    assert result.exit_code == 0, result.output
    evidence = json.loads(route.calls.last.request.content)["replay"]
    assert evidence["receipt"] == {"version": "WINTER10-INR-v1", **approved}
    assert "private" not in str(evidence)


def test_cloud_regression_refuses_lost_approval(mock: respx.MockRouter) -> None:
    winter_payload(mock)
    mock.get(f"{API}/crashes").respond(200, json={"items": [crash("RESOLVED")]})
    mock.get(f"{API}/crashes/{CRASH_ID}").respond(200, json=crash("RESOLVED", price_required=True))
    result = run("regress")
    assert result.exit_code == 1
    assert "Missing or stale price approval" in result.output
