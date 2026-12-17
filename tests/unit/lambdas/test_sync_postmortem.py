from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest
from botocore.exceptions import ClientError

from tests.conftest import KB_DOCS_BUCKET, AwsEnv, LambdaContext, put_crash

CRASH_ID = "crs_20261218T101502Z_9f3a1c2b"
RESOLUTION = {
    "crash_id": CRASH_ID,
    "fix_commit": "a1b2c3d",
    "fix_summary": "Use Decimal for coupon rate (RB-001)",
    "resolved_by": "dev",
    "replay": {
        "passed": True,
        "target": "http://localhost:8000",
        "before_status": 500,
        "after_status": 200,
        "duration_ms": 14,
        "replayed_at": "2026-12-18T10:20:00.000Z",
    },
    "accepted_at": "2026-12-18T10:20:01.000Z",
}
DIAGNOSIS = {
    "summary": "Coupon discount multiplies a Decimal by a float.",
    "root_cause": "apply_coupon multiplies the Decimal subtotal by a float rate.",
    "category": "TYPE_MISMATCH",
    "confidence": 0.86,
    "suspected_file": "demo_app/pricing.py",
    "suspected_function": "apply_coupon",
    "runbook_ids": ["RB-001"],
    "fix_patch": "--- a/demo_app/pricing.py\n+++ b/demo_app/pricing.py\n-    rate = X\n+    rate = Y\n",
    "citations": [{"runbook_id": "RB-001", "s3_uri": "s3://kb/runbooks/rb-001-money-decimal-arithmetic.md"}],
}


@dataclass
class FakeBedrockAgent:
    calls: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None

    def start_ingestion_job(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.error:
            raise ClientError({"Error": {"Code": self.error, "Message": "x"}}, "StartIngestionJob")
        return {"ingestionJob": {"ingestionJobId": "JOB123", "status": "STARTING"}}


@pytest.fixture
def sync(aws_env: AwsEnv) -> tuple[Any, FakeBedrockAgent]:
    from sync_postmortem import handler

    agent = FakeBedrockAgent()
    aws_env.extra_clients["bedrock-agent"] = agent
    return handler, agent


def item(aws_env: AwsEnv) -> dict[str, Any]:
    return dict(aws_env.table.get_item(Key={"pk": f"CRASH#{CRASH_ID}", "sk": "META"})["Item"])


def test_postmortem_written_and_ingested_l29(
    sync: tuple[Any, FakeBedrockAgent], aws_env: AwsEnv, lambda_context: LambdaContext
) -> None:
    handler, agent = sync
    put_crash(aws_env, CRASH_ID, "AWAITING_FIX", diagnosis=DIAGNOSIS, diagnosis_source="AGENT")
    result = handler.handler({"crash_id": CRASH_ID, "resolution": RESOLUTION}, lambda_context)
    assert result == {
        "written": True,
        "postmortem_key": f"postmortems/{CRASH_ID}.md",
        "kb_sync_status": "WRITTEN",
        "ingestion_job_id": "JOB123",
    }
    body = aws_env.s3.get_object(Bucket=KB_DOCS_BUCKET, Key=f"postmortems/{CRASH_ID}.md")["Body"].read().decode()
    assert body.startswith(f"# Post-mortem {CRASH_ID}: TypeError on POST /checkout")
    assert "Fix commit `a1b2c3d`" in body
    assert "```diff" in body
    meta = json.loads(
        aws_env.s3.get_object(Bucket=KB_DOCS_BUCKET, Key=f"postmortems/{CRASH_ID}.md.metadata.json")["Body"].read()
    )
    assert meta["metadataAttributes"]["doc_type"] == "postmortem"
    stored = item(aws_env)
    assert stored["status"] == "RESOLVED"
    assert stored["postmortem_s3_uri"] == f"s3://{KB_DOCS_BUCKET}/postmortems/{CRASH_ID}.md"
    assert stored["kb_ingestion_job_id"] == "JOB123"
    assert agent.calls[0] == {
        "knowledgeBaseId": "KBTEST1234",
        "dataSourceId": "DSTEST1234",
        "description": f"postmortem {CRASH_ID}",
    }


def test_pii_in_diagnosis_skips_write_l30(
    sync: tuple[Any, FakeBedrockAgent], aws_env: AwsEnv, lambda_context: LambdaContext
) -> None:
    handler, agent = sync
    leaky = {**DIAGNOSIS, "root_cause": "customer priya@example.in"}
    put_crash(aws_env, CRASH_ID, "AWAITING_FIX", diagnosis=leaky)
    result = handler.handler({"crash_id": CRASH_ID, "resolution": RESOLUTION}, lambda_context)
    assert result["written"] is False
    assert result["kb_sync_status"] == "SKIPPED_PII"
    assert aws_env.s3.list_objects_v2(Bucket=KB_DOCS_BUCKET).get("KeyCount", 0) == 0
    assert item(aws_env)["status"] == "RESOLVED"
    assert agent.calls == []


@pytest.mark.parametrize("code", ["ConflictException", "ThrottlingException", "ValidationException"])
def test_ingestion_refusal_is_not_fatal(
    sync: tuple[Any, FakeBedrockAgent], aws_env: AwsEnv, lambda_context: LambdaContext, code: str
) -> None:
    """Seen live: a new-account Bedrock hold refuses ingestion with ValidationException."""
    handler, agent = sync
    agent.error = code
    put_crash(aws_env, CRASH_ID, "AWAITING_FIX", diagnosis=DIAGNOSIS)
    result = handler.handler({"crash_id": CRASH_ID, "resolution": RESOLUTION}, lambda_context)
    assert result["written"] is True
    assert result["ingestion_job_id"] is None
    assert item(aws_env)["status"] == "RESOLVED"


def test_loopback_replay_target_does_not_block_the_postmortem() -> None:
    """Seen live: resolving with --target http://127.0.0.1:8101 made the detector flag 'IP'."""
    from shared.detector import detect
    from sync_postmortem.render import render_postmortem

    item = {"crash_id": CRASH_ID, "status": "AWAITING_FIX", "diagnosis": DIAGNOSIS, "route": "POST /checkout"}
    resolution = {**RESOLUTION, "replay": {**RESOLUTION["replay"], "target": "http://127.0.0.1:8101"}}
    markdown = render_postmortem(item, resolution, "2026-12-18T10:30:00.000Z")
    assert "127.0.0.1" not in markdown
    assert detect(markdown) == []
