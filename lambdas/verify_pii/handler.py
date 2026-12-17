"""btm-verify-pii: Layer 2, fail-closed re-scan of the stored crash snapshot.

Returns ``BLOCKED`` for any finding or unreadable input, and raises on anything
it cannot judge; the state machine routes both to ``MarkPiiBlocked``.
"""

from __future__ import annotations

import json
import os
from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit
from aws_lambda_powertools.utilities.typing import LambdaContext
from botocore.exceptions import ClientError

from shared import aws
from shared.constants import CRASH_ID_RE, SNAPSHOT_MAX_BYTES, Status
from shared.ddb import transition
from shared.detector import Finding, VerifyResult, verify_snapshot_bytes

logger = Logger()
tracer = Tracer()
metrics = Metrics()


class SnapshotMissingError(Exception):
    pass


def _result(verdict: VerifyResult) -> dict[str, Any]:
    return {
        "verdict": verdict.verdict,
        "findings_count": len(verdict.findings),
        "findings": [{"path": f.path, "kind": f.kind} for f in verdict.findings],
    }


@tracer.capture_method
def verify(crash_id: str, snapshot_key: str) -> VerifyResult:
    if not CRASH_ID_RE.fullmatch(crash_id) or snapshot_key != f"crashes/{crash_id}.json":
        return VerifyResult("BLOCKED", [Finding("$", "SCHEMA")])
    bucket = os.environ["BTM_CRASH_BUCKET"]
    max_bytes = int(os.environ.get("BTM_SNAPSHOT_MAX_BYTES", SNAPSHOT_MAX_BYTES))
    s3 = aws.client("s3")
    try:
        head = s3.head_object(Bucket=bucket, Key=snapshot_key)
    except ClientError as err:
        if aws.error_code(err) in {"404", "NoSuchKey", "NotFound"}:
            raise SnapshotMissingError(crash_id) from err
        raise
    if int(head["ContentLength"]) > max_bytes:
        return VerifyResult("BLOCKED", [Finding("$", "SIZE_LIMIT")])
    raw: bytes = s3.get_object(Bucket=bucket, Key=snapshot_key)["Body"].read()
    result = verify_snapshot_bytes(raw, max_bytes=max_bytes)
    if result.verdict == "CLEAN" and json.loads(raw).get("crash_id") != crash_id:
        return VerifyResult("BLOCKED", [Finding("$.crash_id", "SCHEMA")])
    return result


@logger.inject_lambda_context(log_event=False, clear_state=True)
@tracer.capture_lambda_handler
@metrics.log_metrics(capture_cold_start_metric=True)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    crash_id = str(event["crash_id"])
    logger.append_keys(crash_id=crash_id)
    tracer.put_annotation(key="crash_id", value=crash_id)
    result = verify(crash_id, str(event["snapshot_key"]))
    if result.verdict == "CLEAN":
        transition(
            aws.table(),
            crash_id,
            allowed_from=[Status.CAPTURED],
            to=Status.PII_VERIFIED,
            actor="btm-verify-pii",
            set_fields={"pii_verdict": "CLEAN", "pii_findings_count": 0},
        )
        metrics.add_metric(name="PiiClean", unit=MetricUnit.Count, value=1)
    else:
        metrics.add_metric(name="PiiBlocked", unit=MetricUnit.Count, value=1)
    kinds = sorted({f.kind for f in result.findings})
    logger.info("pii verdict", extra={"crash_id": crash_id, "verdict": result.verdict, "kinds": kinds})
    return _result(result)
