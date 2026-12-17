"""btm-sync-postmortem: write the resolved crash's post-mortem into the KB and re-ingest."""

from __future__ import annotations

import json
import os
from typing import Any

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit
from aws_lambda_powertools.utilities.typing import LambdaContext
from botocore.exceptions import ClientError

from shared import aws
from shared.constants import Status
from shared.ddb import crash_key, from_ddb, transition
from shared.detector import detect
from shared.ids import utc_now_iso
from sync_postmortem.render import render_postmortem

logger = Logger()
tracer = Tracer()
metrics = Metrics()


@tracer.capture_method
def start_ingestion(crash_id: str) -> str | None:
    try:
        response = aws.client("bedrock-agent").start_ingestion_job(
            knowledgeBaseId=os.environ["BTM_KB_ID"],
            dataSourceId=os.environ["BTM_KB_DATA_SOURCE_ID"],
            description=f"postmortem {crash_id}",
        )
    except ClientError as err:
        # The post-mortem is already in S3, so the next successful ingestion picks it up.
        # Never fail the resolution over it: a busy KB (ConflictException), throttling, or a
        # refused embedding call (ValidationException, e.g. a new-account Bedrock hold) all defer.
        code = aws.error_code(err)
        logger.warning("kb ingestion deferred", extra={"crash_id": crash_id, "error_code": code})
        metrics.add_metric(name="KbIngestionDeferred", unit=MetricUnit.Count, value=1)
        return None
    return str(response["ingestionJob"]["ingestionJobId"])


@logger.inject_lambda_context(log_event=False, clear_state=True)
@tracer.capture_lambda_handler
@metrics.log_metrics(capture_cold_start_metric=True)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    crash_id = str(event["crash_id"])
    logger.append_keys(crash_id=crash_id)
    tracer.put_annotation(key="crash_id", value=crash_id)
    resolution: dict[str, Any] = dict(event.get("resolution") or {})
    raw = aws.table().get_item(Key=crash_key(crash_id), ConsistentRead=True).get("Item")
    if not raw:
        raise KeyError(f"crash {crash_id} not found")
    item = dict(from_ddb(raw))
    resolved_at = utc_now_iso()
    markdown = render_postmortem(item, resolution, resolved_at)

    bucket = os.environ["BTM_KB_DOCS_BUCKET"]
    key = f"postmortems/{crash_id}.md"
    fields: dict[str, Any] = {"resolved_at": resolved_at}
    written = not detect(markdown)
    job_id: str | None = None
    if written:
        diagnosis = item.get("diagnosis") or {}
        metadata = {
            "metadataAttributes": {
                "doc_id": f"PM-{crash_id}",
                "doc_type": "postmortem",
                "service": str(item.get("service_name", "checkout-orders")),
                "fingerprint": str(item.get("fingerprint", "")),
                "category": str(diagnosis.get("category", "UNKNOWN")),
            }
        }
        s3 = aws.client("s3")
        s3.put_object(Bucket=bucket, Key=key, Body=markdown.encode(), ContentType="text/markdown")
        s3.put_object(
            Bucket=bucket,
            Key=f"{key}.metadata.json",
            Body=json.dumps(metadata).encode(),
            ContentType="application/json",
        )
        fields.update(
            postmortem_key=key,
            postmortem_s3_uri=f"s3://{bucket}/{key}",
            kb_sync_status="WRITTEN",
        )
    else:
        fields["kb_sync_status"] = "SKIPPED_PII"
        metrics.add_metric(name="PostMortemSkippedPii", unit=MetricUnit.Count, value=1)

    transition(
        aws.table(),
        crash_id,
        allowed_from=[Status.AWAITING_FIX],
        to=Status.RESOLVED,
        actor="btm-sync-postmortem",
        set_fields=fields,
    )
    if written:
        job_id = start_ingestion(crash_id)
        if job_id:
            aws.table().update_item(
                Key=crash_key(crash_id),
                UpdateExpression="SET kb_ingestion_job_id = :j",
                ExpressionAttributeValues={":j": job_id},
            )
    logger.info("post-mortem synced", extra={"crash_id": crash_id, "written": written})
    return {
        "written": written,
        "postmortem_key": key if written else None,
        "kb_sync_status": fields["kb_sync_status"],
        "ingestion_job_id": job_id,
    }
