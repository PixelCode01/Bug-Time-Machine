"""Walk a crash through every Lambda the way the synthesized state machine wires them.

Each task's input is built from the *synthesized* ASL Parameters (JSONPath resolved
against the running execution state) and each result is stored at its ResultPath, so
any mismatch between the state machine and a handler's event contract fails here.
"""

from __future__ import annotations

import json
from typing import Any

import aws_cdk as cdk
import pytest

from shared.models import CrashReport
from shared.scrubber import scrub_report
from tests.conftest import AwsEnv, LambdaContext, http_event, raw_report
from tests.unit.lambdas.test_diagnose_agent import agent_output, install_agent

TASK_TOKEN = "task-token-0001"


@pytest.fixture(scope="module")
def states() -> dict[str, Any]:
    from btm_infra.stack import BtmStack

    stack = BtmStack(cdk.App(), "BtmStack", env=cdk.Environment(account="111111111111", region="ap-southeast-2"))
    template = cdk.assertions.Template.from_stack(stack).to_json()
    machine = next(r for r in template["Resources"].values() if r["Type"] == "AWS::StepFunctions::StateMachine")
    parts = machine["Properties"]["DefinitionString"]["Fn::Join"][1]
    return dict(json.loads("".join(p if isinstance(p, str) else "TOKEN" for p in parts))["States"])


def _path(state: dict[str, Any], path: str) -> Any:
    if path == "$$.Task.Token":
        return TASK_TOKEN
    value: Any = state
    for part in path.removeprefix("$.").split("."):
        value = value[part]
    return value


def render(template: Any, state: dict[str, Any]) -> Any:
    """Resolve an ASL Parameters/Payload template against the execution state."""
    if isinstance(template, dict):
        out: dict[str, Any] = {}
        for key, value in template.items():
            if key.endswith(".$"):
                out[key[:-2]] = _path(state, value)
            else:
                out[key] = render(value, state)
        return out
    return template


def payload_for(states: dict[str, Any], name: str, state: dict[str, Any]) -> dict[str, Any]:
    params = states[name]["Parameters"]
    return dict(render(params.get("Payload", params), state))


def store(states: dict[str, Any], name: str, state: dict[str, Any], result: Any) -> None:
    result_path = states[name]["ResultPath"]
    assert "ResultSelector" not in states[name]
    state[result_path.removeprefix("$.")] = result


def choice_next(states: dict[str, Any], state: dict[str, Any]) -> str:
    choice = states["PiiVerdict"]
    for rule in choice["Choices"]:
        checks = rule["And"]
        if all(
            ("IsPresent" in c and (_safe(state, c["Variable"]) is not None) == c["IsPresent"])
            or ("StringEquals" in c and _safe(state, c["Variable"]) == c["StringEquals"])
            for c in checks
        ):
            return str(rule["Next"])
    return str(choice["Default"])


def _safe(state: dict[str, Any], path: str) -> Any:
    try:
        return _path(state, path)
    except (KeyError, TypeError):
        return None


def call_api(ingest: Any, ctx: LambdaContext, method: str, path: str, body: Any = None) -> tuple[int, Any]:
    response = ingest.handler(http_event(method, path, body=body), ctx)
    return response["statusCode"], json.loads(response.get("body") or "null")


def test_crash_flows_from_capture_to_resolved(
    states: dict[str, Any], aws_env: AwsEnv, lambda_context: LambdaContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    from diagnose_agent import handler as diagnose
    from ingest import handler as ingest
    from sync_postmortem import handler as sync
    from verify_pii import handler as verify

    ingest._token_cache.clear()
    aws_env.extra_clients["bedrock-agent"] = type(
        "BA", (), {"start_ingestion_job": staticmethod(lambda **_: {"ingestionJob": {"ingestionJobId": "J1"}})}
    )()
    install_agent(monkeypatch, aws_env, output=agent_output())

    report = CrashReport.model_validate(scrub_report(raw_report())).model_dump(mode="json")
    status, body = call_api(ingest, lambda_context, "POST", "/crashes", report)
    assert status == 202
    crash_id = body["crash_id"]
    execution: dict[str, Any] = json.loads(aws_env.sfn.started[0]["input"])

    store(states, "VerifyPII", execution, verify.handler(payload_for(states, "VerifyPII", execution), lambda_context))
    assert choice_next(states, execution) == "DiagnoseWithAgent"

    diagnosis = diagnose.handler(payload_for(states, "DiagnoseWithAgent", execution), lambda_context)
    store(states, "DiagnoseWithAgent", execution, diagnosis)
    assert states["DiagnoseWithAgent"]["Next"] == "WaitForFixVerification"

    park_event = payload_for(states, "WaitForFixVerification", execution)
    assert park_event == {"action": "park_task_token", "crash_id": crash_id, "task_token": TASK_TOKEN}
    assert ingest.handler(park_event, lambda_context) == {"parked": True}

    status, view = call_api(ingest, lambda_context, "GET", f"/crashes/{crash_id}")
    assert (status, view["status"], view["has_task_token"]) == (200, "AWAITING_FIX", True)
    status, payload = call_api(ingest, lambda_context, "GET", f"/crashes/{crash_id}/payload")
    assert status == 200
    assert payload["request"]["body"]["customer"]["email"] == "[REDACTED:EMAIL]"

    resolve_body = {
        "fix_commit": "a1b2c3d",
        "fix_summary": "Use Decimal for coupon rate (RB-001)",
        "resolved_by": "dev",
        "replay": {
            "passed": True,
            "receipt": view["approved_receipt"],
            "target": "http://localhost:8000",
            "before_status": 500,
            "after_status": 200,
            "duration_ms": 12,
            "replayed_at": "2026-12-18T10:20:00.000Z",
        },
    }
    assert call_api(ingest, lambda_context, "POST", f"/crashes/{crash_id}/resolve", resolve_body)[0] == 202
    success = aws_env.sfn.successes[0]
    assert success["taskToken"] == TASK_TOKEN
    store(states, "WaitForFixVerification", execution, json.loads(success["output"]))

    result = sync.handler(payload_for(states, "SyncPostMortem", execution), lambda_context)
    store(states, "SyncPostMortem", execution, result)
    assert result["written"] is True

    status, view = call_api(ingest, lambda_context, "GET", f"/crashes/{crash_id}")
    assert view["status"] == "RESOLVED"
    assert view["postmortem_s3_uri"].endswith(f"postmortems/{crash_id}.md")
    assert [h["status"] for h in view["history"]] == [
        "CAPTURED",
        "PII_VERIFIED",
        "DIAGNOSED",
        "AWAITING_FIX",
        "RESOLVED",
    ]


def test_canary_is_routed_to_blocked(states: dict[str, Any], aws_env: AwsEnv, lambda_context: LambdaContext) -> None:
    from ingest import handler as ingest
    from verify_pii import handler as verify

    ingest._token_cache.clear()
    status, _ = call_api(ingest, lambda_context, "POST", "/demo/trigger/pii-canary")
    assert status == 202
    execution: dict[str, Any] = json.loads(aws_env.sfn.started[0]["input"])
    store(states, "VerifyPII", execution, verify.handler(payload_for(states, "VerifyPII", execution), lambda_context))
    assert execution["pii"]["verdict"] == "BLOCKED"
    assert choice_next(states, execution) == "MarkPiiBlocked"
    delete = states["DeleteBlockedSnapshot"]["Parameters"]
    assert render(delete, execution)["Key"] == execution["snapshot_key"]


def test_fallback_payload_carries_agent_error(states: dict[str, Any]) -> None:
    execution = {"crash_id": "crs_20261218T101502Z_9f3a1c2b", "agent_error": {"Error": "BedrockThrottledError"}}
    assert payload_for(states, "DeterministicFallbackDiagnosis", execution) == {
        "crash_id": "crs_20261218T101502Z_9f3a1c2b",
        "mode": "fallback",
        "agent_error": "BedrockThrottledError",
    }
