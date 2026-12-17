from __future__ import annotations

import json
from typing import Any

import pytest

from tests.conftest import CRASH_BUCKET, AwsEnv, LambdaContext, put_crash, put_snapshot, snapshot_dict

CRASH_ID = "crs_20261218T101502Z_9f3a1c2b"
EVENT = {"crash_id": CRASH_ID, "snapshot_key": f"crashes/{CRASH_ID}.json"}
JWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJjYW5hcnkifQ.c2lnbmF0dXJlLWNhbmFyeQ"


@pytest.fixture
def verify(aws_env: AwsEnv) -> Any:
    from verify_pii import handler

    put_crash(aws_env, CRASH_ID, "CAPTURED")
    return handler


def status(env: AwsEnv) -> str:
    return str(env.table.get_item(Key={"pk": f"CRASH#{CRASH_ID}", "sk": "META"})["Item"]["status"])


def test_clean_snapshot_v01(verify: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    put_snapshot(aws_env, snapshot_dict())
    result = verify.handler(EVENT, lambda_context)
    assert result == {"verdict": "CLEAN", "findings_count": 0, "findings": []}
    assert status(aws_env) == "PII_VERIFIED"


def _mutate(path: str, value: Any) -> dict[str, Any]:
    snap = snapshot_dict()
    target: Any = snap
    keys = path.split(".")
    for key in keys[:-1]:
        target = target[int(key)] if key.isdigit() else target[key]
    target[keys[-1]] = value
    return snap


@pytest.mark.parametrize(
    ("path", "value", "kind"),
    [
        pytest.param("request.body.customer.email", "priya.sharma@example.in", "EMAIL", id="V02"),
        pytest.param("request.headers.authorization", f"Bearer {JWT}", "SECRET_HEADER", id="V03"),
        pytest.param("exception.traceback_text", f"token={JWT}", "JWT", id="V04"),
        pytest.param("request.query", {"ref": "2345 6789 0123"}, "AADHAAR", id="V05"),
        pytest.param("request.body.customer.phone", "+91 98765 43210", "PHONE_IN", id="V06"),
        pytest.param("request.headers.cookie", "session=abc", "SECRET_HEADER", id="V13"),
        pytest.param("request.body.payment", {"priya@example.in": 1}, "EMAIL", id="V11-key"),
        pytest.param("exception.message", "pan ABCDE1234F failed", "PAN", id="pan-in-message"),
    ],
)
def test_raw_pii_blocks(
    verify: Any, aws_env: AwsEnv, lambda_context: LambdaContext, path: str, value: Any, kind: str
) -> None:
    put_snapshot(aws_env, _mutate(path, value))
    result = verify.handler(EVENT, lambda_context)
    assert result["verdict"] == "BLOCKED"
    assert kind in {f["kind"] for f in result["findings"]}
    assert status(aws_env) == "CAPTURED"


def test_findings_never_contain_values_v12(
    verify: Any, aws_env: AwsEnv, lambda_context: LambdaContext, capsys: pytest.CaptureFixture[str]
) -> None:
    put_snapshot(aws_env, _mutate("request.body.customer.email", "priya.sharma@example.in"))
    result = verify.handler(EVENT, lambda_context)
    assert result["findings"] == [{"path": "$.request.body.customer.email", "kind": "EMAIL"}]
    assert "priya.sharma@example.in" not in json.dumps(result)
    assert "priya.sharma@example.in" not in capsys.readouterr().out


def test_unparseable_v07(verify: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    aws_env.s3.put_object(Bucket=CRASH_BUCKET, Key=EVENT["snapshot_key"], Body=b"{not json")
    assert verify.handler(EVENT, lambda_context)["findings"][0]["kind"] == "PARSE_ERROR"


def test_missing_object_raises_v08(verify: Any, lambda_context: LambdaContext) -> None:
    with pytest.raises(verify.SnapshotMissingError):
        verify.handler(EVENT, lambda_context)


def test_size_checked_before_download_v09(verify: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    aws_env.s3.put_object(Bucket=CRASH_BUCKET, Key=EVENT["snapshot_key"], Body=b"x" * 300_000)
    result = verify.handler(EVENT, lambda_context)
    assert result["findings"] == [{"path": "$", "kind": "SIZE_LIMIT"}]


def test_schema_v10(verify: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    put_snapshot(aws_env, _mutate("schema_version", "2.0"))
    assert verify.handler(EVENT, lambda_context)["findings"][0]["kind"] == "SCHEMA"


def test_snapshot_for_other_crash_blocked(verify: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    other = snapshot_dict(crash_id="crs_20261218T101502Z_00000000")
    aws_env.s3.put_object(Bucket=CRASH_BUCKET, Key=EVENT["snapshot_key"], Body=json.dumps(other).encode())
    assert verify.handler(EVENT, lambda_context)["verdict"] == "BLOCKED"


def test_mismatched_key_blocked(verify: Any, lambda_context: LambdaContext) -> None:
    result = verify.handler({"crash_id": CRASH_ID, "snapshot_key": "runbooks/x.md"}, lambda_context)
    assert result["verdict"] == "BLOCKED"


def test_retry_is_idempotent_v15(verify: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    put_snapshot(aws_env, snapshot_dict())
    verify.handler(EVENT, lambda_context)
    assert verify.handler(EVENT, lambda_context)["verdict"] == "CLEAN"
    assert status(aws_env) == "PII_VERIFIED"


def test_blocked_status_rejects_clean_transition_v16(
    verify: Any, aws_env: AwsEnv, lambda_context: LambdaContext
) -> None:
    from shared.ddb import InvalidTransitionError

    put_crash(aws_env, CRASH_ID, "PII_BLOCKED")
    put_snapshot(aws_env, snapshot_dict())
    with pytest.raises(InvalidTransitionError):
        verify.handler(EVENT, lambda_context)


def test_every_log_line_carries_the_crash_id(verify: Any, aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    import io

    buffer = io.StringIO()
    previous = verify.logger.registered_handler.setStream(buffer)
    try:
        put_snapshot(aws_env, snapshot_dict())
        verify.handler(EVENT, lambda_context)
    finally:
        verify.logger.registered_handler.setStream(previous)
    lines = [json.loads(line) for line in buffer.getvalue().splitlines() if line.startswith("{")]
    logs = [line for line in lines if "level" in line]
    assert logs, "expected structured log output"
    assert all(line.get("crash_id") == CRASH_ID for line in logs)
    assert JWT not in json.dumps(lines)
