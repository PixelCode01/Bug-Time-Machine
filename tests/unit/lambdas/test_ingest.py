from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from shared.constants import CRASH_ID_RE
from shared.models import CrashReport
from shared.scrubber import scrub_report
from tests.conftest import (
    CRASH_BUCKET,
    AwsEnv,
    LambdaContext,
    http_event,
    put_crash,
    put_snapshot,
    raw_report,
    snapshot_dict,
)


@pytest.fixture
def ingest(aws_env: AwsEnv) -> Any:
    from ingest import handler

    handler._token_cache.clear()
    return handler


def call(module: Any, event: dict[str, Any], ctx: LambdaContext) -> tuple[int, Any]:
    response = module.handler(event, ctx)
    body = response.get("body") or "null"
    return response["statusCode"], json.loads(body)


def s1_report() -> dict[str, Any]:
    return CrashReport.model_validate(scrub_report(raw_report())).model_dump(mode="json")


def test_post_crash_l01(ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    status, body = call(ingest, http_event("POST", "/crashes", body=s1_report()), lambda_context)
    assert status == 202
    crash_id = body["crash_id"]
    assert CRASH_ID_RE.fullmatch(crash_id)
    assert body["status"] == "CAPTURED"
    obj = aws_env.s3.get_object(Bucket=CRASH_BUCKET, Key=f"crashes/{crash_id}.json")
    data = obj["Body"].read()
    assert obj["ServerSideEncryption"] == "AES256"
    item = aws_env.table.get_item(Key={"pk": f"CRASH#{crash_id}", "sk": "META"})["Item"]
    assert item["status"] == "CAPTURED"
    assert item["route"] == "POST /checkout"
    assert item["snapshot_sha256"] == hashlib.sha256(data).hexdigest()
    assert item["execution_arn"].endswith(f":{crash_id}")
    started = aws_env.sfn.started[0]
    assert started["name"] == crash_id
    assert json.loads(started["input"]) == {"crash_id": crash_id, "snapshot_key": f"crashes/{crash_id}.json"}


def test_auth_missing_and_wrong_token(ingest: Any, lambda_context: LambdaContext) -> None:
    assert call(ingest, http_event("GET", "/crashes", token=None), lambda_context)[0] == 401
    status, body = call(ingest, http_event("GET", "/crashes", token="wrong"), lambda_context)
    assert status == 403
    assert body["error"]["code"] == "FORBIDDEN"


def test_rotated_token_takes_effect_after_the_cache_ttl(
    ingest: Any, lambda_context: LambdaContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    import boto3

    assert call(ingest, http_event("GET", "/crashes"), lambda_context)[0] == 200
    secret_arn = ingest.os.environ["BTM_TOKEN_SECRET_ARN"]
    boto3.client("secretsmanager").put_secret_value(SecretId=secret_arn, SecretString="rotated-token-0123456789")
    # Still cached: the old token keeps working until the TTL passes.
    assert call(ingest, http_event("GET", "/crashes"), lambda_context)[0] == 200
    clock = ingest.time.monotonic() + ingest.TOKEN_TTL_S + 1
    monkeypatch.setattr(ingest.time, "monotonic", lambda: clock)
    assert call(ingest, http_event("GET", "/crashes"), lambda_context)[0] == 403
    assert call(ingest, http_event("GET", "/crashes", token="rotated-token-0123456789"), lambda_context)[0] == 200


def test_payload_too_large_l02(ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    status, body = call(ingest, http_event("POST", "/crashes", raw_body="x" * 262_145), lambda_context)
    assert status == 413
    assert body["error"]["code"] == "PAYLOAD_TOO_LARGE"
    assert aws_env.sfn.started == []


def test_validation_error_lists_paths_not_values_l03(ingest: Any, lambda_context: LambdaContext) -> None:
    report = s1_report()
    del report["exception"]
    report["service"]["git_sha"] = "NOT-A-SHA-secretvalue"
    status, body = call(ingest, http_event("POST", "/crashes", body=report), lambda_context)
    assert status == 400
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert "exception" in body["error"]["message"]
    assert "secretvalue" not in json.dumps(body)


@pytest.mark.parametrize("scenario", ["checkout-gst-decimal", "payment-webhook-unsigned-ping", "refund-rupee-string"])
def test_demo_trigger_scrubs_fixture(
    ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext, scenario: str
) -> None:
    status, body = call(ingest, http_event("POST", f"/demo/trigger/{scenario}"), lambda_context)
    assert status == 202
    assert body["scenario_id"] == scenario
    assert body["simulated_input"]["client_ip"] == "49.36.12.7"
    stored = aws_env.s3.get_object(Bucket=CRASH_BUCKET, Key=f"crashes/{body['crash_id']}.json")["Body"].read()
    assert b"priya.sharma@example.in" not in stored
    assert b"49.36.12.7" not in stored


def test_demo_trigger_pii_canary_stores_raw_l04(ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    status, body = call(ingest, http_event("POST", "/demo/trigger/pii-canary"), lambda_context)
    assert status == 202
    stored = aws_env.s3.get_object(Bucket=CRASH_BUCKET, Key=f"crashes/{body['crash_id']}.json")["Body"].read()
    assert b"canary.user@example.org" in stored
    item = aws_env.table.get_item(Key={"pk": f"CRASH#{body['crash_id']}", "sk": "META"})["Item"]
    assert item["scenario_id"] == "pii-canary"


def test_demo_trigger_unknown_and_disabled_l05_l06(
    ingest: Any, lambda_context: LambdaContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    status, body = call(ingest, http_event("POST", "/demo/trigger/unknown"), lambda_context)
    assert (status, body["error"]["code"]) == (404, "UNKNOWN_SCENARIO")
    monkeypatch.setenv("BTM_ENABLE_DEMO_TRIGGER", "false")
    assert call(ingest, http_event("POST", "/demo/trigger/pii-canary"), lambda_context)[0] == 403


def test_list_merges_statuses_l07(ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    put_crash(aws_env, "crs_20261218T100000Z_00000001", "CAPTURED", created_at="2026-12-18T10:00:00.000Z")
    put_crash(aws_env, "crs_20261218T110000Z_00000002", "RESOLVED", created_at="2026-12-18T11:00:00.000Z")
    put_crash(aws_env, "crs_20261218T120000Z_00000003", "AWAITING_FIX", created_at="2026-12-18T12:00:00.000Z")
    status, body = call(ingest, http_event("GET", "/crashes"), lambda_context)
    assert status == 200
    assert [i["crash_id"][-1] for i in body["items"]] == ["3", "2", "1"]
    assert body["next_token"] is None
    status, body = call(ingest, http_event("GET", "/crashes", query={"status": "RESOLVED"}), lambda_context)
    assert [i["status"] for i in body["items"]] == ["RESOLVED"]
    assert call(ingest, http_event("GET", "/crashes", query={"status": "NOPE"}), lambda_context)[0] == 400


def test_get_crash_hides_internal_fields_l08(ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    crash_id = "crs_20261218T101502Z_9f3a1c2b"
    put_crash(aws_env, crash_id, "AWAITING_FIX", task_token="secret-token")
    status, body = call(ingest, http_event("GET", f"/crashes/{crash_id}"), lambda_context)
    assert status == 200
    assert not {"pk", "sk", "task_token", "expires_at"} & set(body)
    assert body["has_task_token"] is True
    assert "secret-token" not in json.dumps(body)


@pytest.mark.parametrize(
    ("status", "code"),
    [("CAPTURED", 409), ("PII_BLOCKED", 410)],
    ids=["L09-not-verified", "L10-blocked"],
)
def test_payload_gated_by_status(
    ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext, status: str, code: int
) -> None:
    crash_id = "crs_20261218T101502Z_9f3a1c2b"
    put_crash(aws_env, crash_id, status)
    assert call(ingest, http_event("GET", f"/crashes/{crash_id}/payload"), lambda_context)[0] == code


def test_payload_sha_checked_l11(ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    snapshot = snapshot_dict()
    data = put_snapshot(aws_env, snapshot)
    crash_id = snapshot["crash_id"]
    put_crash(aws_env, crash_id, "AWAITING_FIX", snapshot_sha256=hashlib.sha256(data).hexdigest())
    status, body = call(ingest, http_event("GET", f"/crashes/{crash_id}/payload"), lambda_context)
    assert status == 200
    assert body["crash_id"] == crash_id
    put_crash(aws_env, crash_id, "AWAITING_FIX", snapshot_sha256="0" * 64)
    assert call(ingest, http_event("GET", f"/crashes/{crash_id}/payload"), lambda_context)[0] == 500


def resolve_body(passed: bool = True) -> dict[str, Any]:
    return {
        "fix_commit": "a1b2c3d",
        "fix_summary": "Use Decimal for coupon rate (RB-001)",
        "resolved_by": "dev",
        "replay": {
            "passed": passed,
            "target": "http://localhost:8000",
            "before_status": 500,
            "after_status": 200 if passed else 500,
            "duration_ms": 12,
            "replayed_at": "2026-12-18T10:20:00.000Z",
        },
    }


def test_resolve_happy_path_l12(ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    crash_id = "crs_20261218T101502Z_9f3a1c2b"
    put_crash(aws_env, crash_id, "AWAITING_FIX", task_token="tok-123")
    status, body = call(ingest, http_event("POST", f"/crashes/{crash_id}/resolve", body=resolve_body()), lambda_context)
    assert status == 202
    assert body["resolution_accepted"] is True
    assert aws_env.sfn.successes[0]["taskToken"] == "tok-123"
    assert json.loads(aws_env.sfn.successes[0]["output"])["fix_commit"] == "a1b2c3d"
    item = aws_env.table.get_item(Key={"pk": f"CRASH#{crash_id}", "sk": "META"})["Item"]
    assert "task_token" not in item
    assert item["resolution"]["fix_summary"].startswith("Use Decimal")


def test_resolve_requires_passing_replay_l13(ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    crash_id = "crs_20261218T101502Z_9f3a1c2b"
    put_crash(aws_env, crash_id, "AWAITING_FIX", task_token="tok-123")
    event = http_event("POST", f"/crashes/{crash_id}/resolve", body=resolve_body(passed=False))
    status, body = call(ingest, event, lambda_context)
    assert (status, body["error"]["code"]) == (422, "REPLAY_NOT_PASSING")
    assert aws_env.sfn.successes == []


def test_resolve_wrong_state_l14(ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    crash_id = "crs_20261218T101502Z_9f3a1c2b"
    put_crash(aws_env, crash_id, "DIAGNOSED")
    status, body = call(ingest, http_event("POST", f"/crashes/{crash_id}/resolve", body=resolve_body()), lambda_context)
    assert (status, body["error"]["code"]) == (409, "INVALID_STATE")


def test_resolve_expired_token_l15(ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    crash_id = "crs_20261218T101502Z_9f3a1c2b"
    put_crash(aws_env, crash_id, "AWAITING_FIX", task_token="tok-123")
    aws_env.sfn.fail_with = "TaskTimedOut"
    status, body = call(ingest, http_event("POST", f"/crashes/{crash_id}/resolve", body=resolve_body()), lambda_context)
    assert (status, body["error"]["code"]) == (409, "TASK_TOKEN_EXPIRED")
    item = aws_env.table.get_item(Key={"pk": f"CRASH#{crash_id}", "sk": "META"})["Item"]
    assert "resolution" not in item


def test_invalid_crash_id_l16(ingest: Any, lambda_context: LambdaContext) -> None:
    status, body = call(ingest, http_event("GET", "/crashes/..%2F..%2Fetc"), lambda_context)
    assert (status, body["error"]["code"]) == (400, "INVALID_CRASH_ID")
    assert call(ingest, http_event("GET", "/crashes/crs_20990101T000000Z_deadbeef"), lambda_context)[0] == 404


def test_park_task_token(ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    crash_id = "crs_20261218T101502Z_9f3a1c2b"
    put_crash(aws_env, crash_id, "DIAGNOSED")
    event = {"action": "park_task_token", "crash_id": crash_id, "task_token": "tok-xyz"}
    assert ingest.handler(event, lambda_context) == {"parked": True}
    item = aws_env.table.get_item(Key={"pk": f"CRASH#{crash_id}", "sk": "META"})["Item"]
    assert item["status"] == "AWAITING_FIX"
    assert item["task_token"] == "tok-xyz"
    assert [h["status"] for h in item["history"]][-1] == "AWAITING_FIX"


def test_park_rejects_wrong_state(ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    from shared.ddb import InvalidTransitionError

    crash_id = "crs_20261218T101502Z_9f3a1c2b"
    put_crash(aws_env, crash_id, "RESOLVED")
    with pytest.raises(InvalidTransitionError):
        ingest.handler({"action": "park_task_token", "crash_id": crash_id, "task_token": "t"}, lambda_context)


def test_resolve_reports_time_to_resolve(ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    from datetime import UTC, datetime, timedelta

    from shared.ids import utc_now_iso

    crash_id = "crs_20261218T101502Z_9f3a1c2b"
    captured = utc_now_iso(datetime.now(UTC) - timedelta(minutes=4, seconds=12))
    put_crash(aws_env, crash_id, "AWAITING_FIX", task_token="tok-123", created_at=captured)
    status, body = call(ingest, http_event("POST", f"/crashes/{crash_id}/resolve", body=resolve_body()), lambda_context)
    assert status == 202
    assert 250 <= body["time_to_resolve_seconds"] <= 260


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        ("2026-12-18T10:15:02.311Z", "2026-12-18T10:19:14.900Z", 252),
        ("2026-12-18T10:15:02.311Z", "2026-12-18T10:15:01.000Z", None),
        ("", "2026-12-18T10:15:02.311Z", None),
        ("2026-12-18T10:15:02", "2026-12-18T10:19:14.900Z", None),
    ],
)
def test_seconds_between(ingest: Any, start: str, end: str, expected: int | None) -> None:
    assert ingest.seconds_between(start, end) == expected


def test_list_limit_allows_500_so_a_storm_does_not_hide_other_problems(
    ingest: Any, lambda_context: LambdaContext
) -> None:
    ok = call(ingest, http_event("GET", "/crashes", query={"limit": "500"}), lambda_context)
    assert ok[0] == 200
    too_many = call(ingest, http_event("GET", "/crashes", query={"limit": "501"}), lambda_context)
    assert too_many[0] == 400


def test_capture_and_callback_for_exact_receipt(ingest: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    from pathlib import Path

    source = json.loads((Path(__file__).resolve().parents[3] / "scripts/winter10-snapshot.json").read_text())
    for key in ("crash_id", "ingested_at", "fingerprint"):
        del source[key]

    def submit() -> dict[str, Any]:
        status, response = call(ingest, http_event("POST", "/crashes", body=source), lambda_context)
        assert status == 202
        return call(ingest, http_event("GET", "/crashes/" + response["crash_id"]), lambda_context)[1]

    item = submit()
    assert item["price_required"]
    cid = item["crash_id"]
    approved = item["approved_receipt"]
    assert approved["total"] == "2068.25"
    source["request"]["body"]["items"][0]["qty"] = 1
    assert submit()["approved_receipt"]["total"] == "1219.71"
    source["request"]["body"]["coupon_code"] = "UNSUPPORTED"
    unsupported = submit()
    assert unsupported["price_required"]
    assert "approved_receipt" not in unsupported

    key = {"pk": "CRASH#" + cid, "sk": "META"}
    aws_env.table.update_item(
        Key=key,
        UpdateExpression="SET #s=:s, task_token=:t",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": "AWAITING_FIX", ":t": "test-token"},
    )

    def send(receipt: dict[str, str] | None) -> int:
        body = resolve_body()
        if receipt is not None:
            body["replay"]["receipt"] = receipt
        return call(ingest, http_event("POST", f"/crashes/{cid}/resolve", body=body), lambda_context)[0]

    assert send(None) == 422
    for field, value in (("version", "OLD"), ("gst", "0.00"), ("total", "2298.05"), ("currency", "USD")):
        assert send({**approved, field: value}) == 422
    aws_env.table.update_item(Key=key, UpdateExpression="REMOVE approved_receipt")
    assert send(approved) == 409
    assert not aws_env.sfn.successes
    aws_env.table.update_item(
        Key=key, UpdateExpression="SET approved_receipt=:a", ExpressionAttributeValues={":a": approved}
    )
    assert send(approved) == 202
    assert send(approved) == 409
    assert len(aws_env.sfn.successes) == 1
    assert json.loads(aws_env.sfn.successes[0]["output"])["replay"]["receipt"] == approved
