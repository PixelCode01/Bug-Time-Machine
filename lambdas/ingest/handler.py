"""btm-ingest: the BTM HTTP API and the Step Functions task-token parking step.

API Gateway (payload v2) events are routed by the Powertools resolver. Step
Functions invokes the same function with ``{"action": "park_task_token", ...}``
from the ``WaitForFixVerification`` state.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.event_handler import APIGatewayHttpResolver, Response
from aws_lambda_powertools.metrics import MetricUnit
from aws_lambda_powertools.utilities.typing import LambdaContext
from botocore.exceptions import ClientError
from pydantic import ValidationError

from shared import aws
from shared.constants import (
    CRASH_ID_RE,
    HEADER_TOKEN,
    SNAPSHOT_MAX_BYTES,
    ScenarioId,
    Status,
)
from shared.ddb import crash_key, from_ddb, to_ddb, transition
from shared.ids import fingerprint, new_crash_id, utc_now_iso
from shared.models import CrashReport, CrashSnapshot, ResolutionOutput, ResolveRequest
from shared.promotion import approved_receipt, price_required
from shared.scrubber import scrub_report

logger = Logger()
tracer = Tracer()
metrics = Metrics()
app = APIGatewayHttpResolver()

FIXTURES = Path(__file__).resolve().parent / "fixtures"
PAYLOAD_STATUSES = {Status.PII_VERIFIED, Status.DIAGNOSED, Status.AWAITING_FIX, Status.RESOLVED}
HIDDEN_FIELDS = {"pk", "sk", "task_token", "expires_at"}
EXPIRED_TOKEN_CODES = {"TaskTimedOut", "InvalidToken", "TaskDoesNotExist"}

# Re-read periodically so a rotated token takes effect without a redeploy.
TOKEN_TTL_S = 300.0
_token_cache: dict[str, tuple[str, float]] = {}


class ApiProblem(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _json(status: int, payload: Any) -> Response[str]:
    return Response(
        status_code=status,
        content_type="application/json; charset=utf-8",
        body=json.dumps(payload, default=str),
    )


def _error(status: int, code: str, message: str) -> Response[str]:
    context = getattr(app, "lambda_context", None)
    request_id = getattr(context, "aws_request_id", "local")
    return _json(status, {"error": {"code": code, "message": message, "request_id": request_id}})


@app.exception_handler(ApiProblem)  # type: ignore[untyped-decorator]
def _problem(err: ApiProblem) -> Response[str]:
    return _error(err.status, err.code, err.message)


@app.exception_handler(Exception)  # type: ignore[untyped-decorator]
def _unexpected(err: Exception) -> Response[str]:
    logger.exception("unhandled error")
    return _error(500, "INTERNAL_ERROR", "internal error")


def _expected_token() -> str:
    cached = _token_cache.get("token")
    if cached is None or time.monotonic() - cached[1] > TOKEN_TTL_S:
        secret = aws.client("secretsmanager").get_secret_value(SecretId=os.environ["BTM_TOKEN_SECRET_ARN"])
        cached = (secret["SecretString"], time.monotonic())
        _token_cache["token"] = cached
    return cached[0]


def _authorize() -> None:
    supplied = app.current_event.headers.get(HEADER_TOKEN, "")
    if not supplied:
        raise ApiProblem(401, "UNAUTHORIZED", "missing x-btm-token header")
    if not hmac.compare_digest(supplied.encode(), _expected_token().encode()):
        raise ApiProblem(403, "FORBIDDEN", "invalid x-btm-token")


def _crash_id_param(crash_id: str) -> str:
    if not CRASH_ID_RE.fullmatch(crash_id):
        raise ApiProblem(400, "INVALID_CRASH_ID", "crash_id has an invalid format")
    return crash_id


def _validation_message(err: ValidationError) -> str:
    paths = sorted({".".join(str(p) for p in e["loc"]) or "$" for e in err.errors()})
    return "invalid fields: " + ", ".join(paths)


def _raw_body() -> bytes:
    body = app.current_event.body or ""
    if app.current_event.is_base64_encoded:
        return base64.b64decode(body)
    return body.encode()


def _get_item(crash_id: str) -> dict[str, Any]:
    item = aws.table().get_item(Key=crash_key(crash_id), ConsistentRead=True).get("Item")
    if not item:
        raise ApiProblem(404, "CRASH_NOT_FOUND", "no crash with that id")
    return dict(from_ddb(item))


@tracer.capture_method
def ingest(report: CrashReport) -> dict[str, Any]:
    now = datetime.now(UTC)
    crash_id = new_crash_id(now)
    snapshot = CrashSnapshot(
        **report.model_dump(),
        crash_id=crash_id,
        ingested_at=utc_now_iso(now),
        fingerprint=fingerprint(report.exception.type, report.exception.frames),
    )
    data = snapshot.model_dump_json().encode()
    if len(data) > int(os.environ.get("BTM_SNAPSHOT_MAX_BYTES", SNAPSHOT_MAX_BYTES)):
        raise ApiProblem(413, "PAYLOAD_TOO_LARGE", "snapshot exceeds the size limit")
    key = f"crashes/{crash_id}.json"
    aws.client("s3").put_object(
        Bucket=os.environ["BTM_CRASH_BUCKET"],
        Key=key,
        Body=data,
        ContentType="application/json",
        ServerSideEncryption="AES256",
        Metadata={"btm-schema": "1.0"},
    )
    ttl_days = int(os.environ.get("BTM_RECORD_TTL_DAYS", "30"))
    created = snapshot.ingested_at
    item: dict[str, Any] = {
        **crash_key(crash_id),
        "crash_id": crash_id,
        "status": Status.CAPTURED.value,
        "created_at": created,
        "updated_at": created,
        "service_name": report.service.name,
        "route": f"{report.request.method} {report.request.route_template}",
        "exception_type": report.exception.type,
        "exception_message": report.exception.message,
        "fingerprint": snapshot.fingerprint,
        "git_sha": report.service.git_sha,
        "snapshot_key": key,
        "snapshot_sha256": hashlib.sha256(data).hexdigest(),
        "snapshot_bytes": len(data),
        "scrubber_version": report.scrub.scrubber_version,
        "history": [{"status": Status.CAPTURED.value, "at": created, "actor": "btm-ingest"}],
        "expires_at": int((now + timedelta(days=ttl_days)).timestamp()),
    }
    approval = approved_receipt(report)
    if price_required(report):
        item["price_required"] = True
    if approval:
        item["approved_receipt"] = approval.model_dump()
    if report.scenario_id:
        item["scenario_id"] = report.scenario_id.value
    aws.table().put_item(Item=to_ddb(item), ConditionExpression="attribute_not_exists(pk)")
    execution = aws.client("stepfunctions").start_execution(
        stateMachineArn=os.environ["BTM_STATE_MACHINE_ARN"],
        name=crash_id,
        input=json.dumps({"crash_id": crash_id, "snapshot_key": key}),
    )
    aws.table().update_item(
        Key=crash_key(crash_id),
        UpdateExpression="SET execution_arn = :e",
        ExpressionAttributeValues={":e": execution["executionArn"]},
    )
    metrics.add_metric(name="CrashIngested", unit=MetricUnit.Count, value=1)
    tracer.put_annotation(key="crash_id", value=crash_id)
    logger.info("crash ingested", extra={"crash_id": crash_id, "route": item["route"]})
    return {"crash_id": crash_id, "status": Status.CAPTURED.value, "execution_arn": execution["executionArn"]}


@app.post("/crashes")
def post_crash() -> Response[str]:
    _authorize()
    raw = _raw_body()
    if len(raw) > int(os.environ.get("BTM_SNAPSHOT_MAX_BYTES", SNAPSHOT_MAX_BYTES)):
        raise ApiProblem(413, "PAYLOAD_TOO_LARGE", "body exceeds the size limit")
    try:
        report = CrashReport.model_validate_json(raw)
    except ValidationError as err:
        raise ApiProblem(400, "VALIDATION_ERROR", _validation_message(err)) from err
    return _json(202, ingest(report))


@app.post("/demo/trigger/<scenario_id>")
def trigger(scenario_id: str) -> Response[str]:
    _authorize()
    if os.environ.get("BTM_ENABLE_DEMO_TRIGGER") != "true":
        raise ApiProblem(403, "DEMO_TRIGGER_DISABLED", "demo triggers are disabled")
    try:
        scenario = ScenarioId(scenario_id)
    except ValueError as err:
        raise ApiProblem(404, "UNKNOWN_SCENARIO", "unknown scenario id") from err
    raw: dict[str, Any] = json.loads((FIXTURES / f"{scenario.value}.json").read_text("utf-8"))
    raw["captured_at"] = utc_now_iso()
    raw["scenario_id"] = scenario.value
    simulated_input = raw["request"]
    # The canary skips Layer 1 on purpose so Layer 2 has raw PII to block.
    prepared = raw if scenario is ScenarioId.PII_CANARY else scrub_report(raw)
    result = ingest(CrashReport.model_validate(prepared))
    return _json(202, {**result, "scenario_id": scenario.value, "simulated_input": simulated_input})


def _list_items(status: Status, limit: int, start_key: dict[str, Any] | None) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "IndexName": "StatusCreatedIndex",
        "KeyConditionExpression": "#s = :s",
        "ExpressionAttributeNames": {"#s": "status"},
        "ExpressionAttributeValues": {":s": status.value},
        "ScanIndexForward": False,
        "Limit": limit,
    }
    if start_key:
        kwargs["ExclusiveStartKey"] = start_key
    return dict(aws.table().query(**kwargs))


def _summary(item: dict[str, Any], status: Status) -> dict[str, Any]:
    clean = from_ddb(item)
    return {
        "crash_id": clean["crash_id"],
        "status": status.value,
        "created_at": clean["created_at"],
        "updated_at": clean.get("updated_at", clean["created_at"]),
        "service_name": clean.get("service_name"),
        "route": clean.get("route"),
        "exception_type": clean.get("exception_type"),
        "diagnosis_source": clean.get("diagnosis_source"),
        "scenario_id": clean.get("scenario_id"),
        "fingerprint": clean.get("fingerprint"),
    }


# The dashboard groups crashes into problems; during a storm the newest 100 can all be one bug and hide
# the rest (seen live: 100 storm crashes left "1 problem" on screen). 500 keeps other problems visible.
MAX_LIST_LIMIT = 500


@app.get("/crashes")
def list_crashes() -> Response[str]:
    _authorize()
    params = app.current_event.query_string_parameters or {}
    try:
        limit = int(params.get("limit", "20"))
    except ValueError as err:
        raise ApiProblem(400, "VALIDATION_ERROR", "invalid fields: limit") from err
    if not 1 <= limit <= MAX_LIST_LIMIT:
        raise ApiProblem(400, "VALIDATION_ERROR", "invalid fields: limit")
    if "status" in params:
        try:
            status = Status(params["status"])
        except ValueError as err:
            raise ApiProblem(400, "VALIDATION_ERROR", "invalid fields: status") from err
        start = None
        if params.get("next_token"):
            start = json.loads(base64.urlsafe_b64decode(params["next_token"]))
        page = _list_items(status, limit, start)
        last = page.get("LastEvaluatedKey")
        token = base64.urlsafe_b64encode(json.dumps(from_ddb(last)).encode()).decode() if last else None
        items = [_summary(i, status) for i in page.get("Items", [])]
        return _json(200, {"items": items, "next_token": token})
    merged = [_summary(i, status) for status in Status for i in _list_items(status, limit, None).get("Items", [])]
    merged.sort(key=lambda i: i["created_at"], reverse=True)
    return _json(200, {"items": merged[:limit], "next_token": None})


@app.get("/crashes/<crash_id>")
def get_crash(crash_id: str) -> Response[str]:
    _authorize()
    item = _get_item(_crash_id_param(crash_id))
    view = {k: v for k, v in item.items() if k not in HIDDEN_FIELDS}
    view["has_task_token"] = "task_token" in item
    return _json(200, view)


@app.get("/crashes/<crash_id>/payload")
def get_payload(crash_id: str) -> Response[str]:
    _authorize()
    item = _get_item(_crash_id_param(crash_id))
    status = Status(item["status"])
    if status is Status.PII_BLOCKED:
        raise ApiProblem(410, "PAYLOAD_DELETED", "payload was blocked by PII verification and deleted")
    if status not in PAYLOAD_STATUSES:
        raise ApiProblem(409, "PAYLOAD_NOT_VERIFIED", "payload has not passed PII verification yet")
    data = _checked_bytes(item)
    return Response(status_code=200, content_type="application/json; charset=utf-8", body=data.decode())


def _checked_bytes(item: dict[str, Any]) -> bytes:
    crash_id = item["crash_id"]
    obj = aws.client("s3").get_object(Bucket=os.environ["BTM_CRASH_BUCKET"], Key=item["snapshot_key"])
    data: bytes = obj["Body"].read()
    if hashlib.sha256(data).hexdigest() != item["snapshot_sha256"]:
        logger.error("snapshot hash mismatch", extra={"crash_id": crash_id})
        raise ApiProblem(500, "INTERNAL_ERROR", "stored payload failed its integrity check")
    return data


@app.post("/crashes/<crash_id>/resolve")
def resolve(crash_id: str) -> Response[str]:
    _authorize()
    _crash_id_param(crash_id)
    try:
        req = ResolveRequest.model_validate_json(_raw_body())
    except ValidationError as err:
        raise ApiProblem(400, "VALIDATION_ERROR", _validation_message(err)) from err
    item = _get_item(crash_id)
    if item["status"] != Status.AWAITING_FIX.value or "resolution" in item or "task_token" not in item:
        raise ApiProblem(409, "INVALID_STATE", f"crash is {item['status']}, not awaiting a fix")
    if not req.replay.passed:
        raise ApiProblem(422, "REPLAY_NOT_PASSING", "the fix must pass a replay before resolving")
    checkout = item.get("service_name") == "checkout-orders" and item.get("route") == "POST /checkout"
    if "price_required" in item or "approved_receipt" in item or (checkout and "snapshot_sha256" in item):
        if item.get("price_required") is not True or not item.get("approved_receipt"):
            raise ApiProblem(409, "APPROVAL_INVALID", "Price unverified. Capture a supported checkout with approval.")
        snapshot = CrashSnapshot.model_validate_json(_checked_bytes(item))
        approval = approved_receipt(snapshot)
        if snapshot.crash_id != crash_id or not approval or item["approved_receipt"] != approval.model_dump():
            raise ApiProblem(409, "APPROVAL_INVALID", "missing or stale price approval")
        if req.replay.after_status != 200 or req.replay.receipt != approval:
            raise ApiProblem(422, "PRICE_MISMATCH", "replay must match the approved receipt and version")
    elif req.replay.receipt is not None:
        raise ApiProblem(409, "APPROVAL_MISSING", "this incident has no saved price approval")
    output = ResolutionOutput(
        crash_id=crash_id,
        fix_commit=req.fix_commit,
        fix_summary=req.fix_summary,
        resolved_by=req.resolved_by,
        replay=req.replay,
        accepted_at=utc_now_iso(),
    )
    resolution = output.model_dump(mode="json")
    table = aws.table()
    try:
        table.update_item(
            Key=crash_key(crash_id),
            UpdateExpression="SET resolution = :r, resolve_requested_at = :t, updated_at = :t",
            ConditionExpression=(
                "#s = :awaiting AND attribute_exists(task_token) AND attribute_not_exists(resolution)"
            ),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":r": to_ddb(resolution),
                ":t": output.accepted_at,
                ":awaiting": Status.AWAITING_FIX.value,
            },
        )
    except ClientError as err:
        if aws.error_code(err) == "ConditionalCheckFailedException":
            raise ApiProblem(409, "INVALID_STATE", "crash is no longer awaiting a fix") from err
        raise
    try:
        aws.client("stepfunctions").send_task_success(taskToken=item["task_token"], output=json.dumps(resolution))
    except ClientError as err:
        if aws.error_code(err) in EXPIRED_TOKEN_CODES:
            table.update_item(Key=crash_key(crash_id), UpdateExpression="REMOVE resolution")
            raise ApiProblem(409, "TASK_TOKEN_EXPIRED", "the pipeline is no longer waiting") from err
        raise
    table.update_item(Key=crash_key(crash_id), UpdateExpression="REMOVE task_token")
    metrics.add_metric(name="CrashResolved", unit=MetricUnit.Count, value=1)
    body: dict[str, Any] = {"crash_id": crash_id, "status": Status.AWAITING_FIX.value, "resolution_accepted": True}
    elapsed = seconds_between(str(item.get("created_at", "")), output.accepted_at)
    if elapsed is not None:
        metrics.add_metric(name="TimeToResolve", unit=MetricUnit.Seconds, value=elapsed)
        body["time_to_resolve_seconds"] = elapsed
    return _json(202, body)


def seconds_between(start_iso: str, end_iso: str) -> int | None:
    """Whole seconds from capture to accepted fix, or None if either stamp is unusable."""
    try:
        start = datetime.fromisoformat(start_iso)
        end = datetime.fromisoformat(end_iso)
    except ValueError:
        return None
    if start.tzinfo is None or end.tzinfo is None or end < start:
        return None
    return int((end - start).total_seconds())


@tracer.capture_method
def park_task_token(crash_id: str, task_token: str) -> dict[str, bool]:
    transition(
        aws.table(),
        crash_id,
        allowed_from=[Status.DIAGNOSED],
        to=Status.AWAITING_FIX,
        actor="btm-ingest",
        set_fields={"task_token": task_token},
    )
    logger.info("task token parked", extra={"crash_id": crash_id})
    return {"parked": True}


@logger.inject_lambda_context(log_event=False)
@tracer.capture_lambda_handler
@metrics.log_metrics(capture_cold_start_metric=True)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    if event.get("action") == "park_task_token":
        return park_task_token(str(event["crash_id"]), str(event["task_token"]))
    started = time.perf_counter()
    response = app.resolve(event, context)
    elapsed_ms = (time.perf_counter() - started) * 1000
    metrics.add_metric(name="ApiLatency", unit=MetricUnit.Milliseconds, value=elapsed_ms)
    return response
