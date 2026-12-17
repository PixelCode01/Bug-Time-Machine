"""btm-diagnose-agent: Strands + Bedrock KB diagnosis, or the deterministic fallback.

``{"mode": "agent"}`` runs the agent and raises ``BedrockThrottledError`` /
``DiagnosisAgentError`` so the state machine can retry or fall back.
``{"mode": "fallback"}`` never touches Bedrock.
"""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.metrics import MetricUnit
from aws_lambda_powertools.utilities.typing import LambdaContext
from boto3.dynamodb.conditions import Key

from diagnose_agent.agent import AgentRun, run_agent
from diagnose_agent.fallback import fallback_diagnosis, rule_edits
from shared import aws
from shared.constants import DEFAULT_REPLAY_TARGET, DiagnosisSource, Status
from shared.ddb import crash_key, from_ddb, transition
from shared.edits import render_edits
from shared.ids import utc_now_iso
from shared.models import AgentDiagnosis, CrashSnapshot, DiagnosisResult, PriorIncident

logger = Logger()
tracer = Tracer()
metrics = Metrics()

MAX_PRIOR = 3
PRIOR_PAGES = 5  # at most 500 items read per diagnosis, a few ms on DynamoDB


class CrashNotReadyError(Exception):
    pass


def _load(crash_id: str) -> tuple[dict[str, Any], CrashSnapshot]:
    item = aws.table().get_item(Key=crash_key(crash_id), ConsistentRead=True).get("Item")
    if not item or item.get("status") not in {Status.PII_VERIFIED.value, Status.DIAGNOSED.value}:
        raise CrashNotReadyError(crash_id)
    body = aws.client("s3").get_object(Bucket=os.environ["BTM_CRASH_BUCKET"], Key=item["snapshot_key"])
    return dict(from_ddb(item)), CrashSnapshot.model_validate_json(body["Body"].read())


@tracer.capture_method
def prior_incidents(crash_id: str, fingerprint_value: str) -> list[PriorIncident]:
    # Newest first, paging past unresolved repeats: during a crash storm the newest items with this
    # fingerprint are all still open (seen live: 47 open repeats hid 3 of 4 earlier fixes behind Limit=25).
    found: list[PriorIncident] = []
    kwargs: dict[str, Any] = {
        "IndexName": "FingerprintIndex",
        "KeyConditionExpression": Key("fingerprint").eq(fingerprint_value),
        "ScanIndexForward": False,
        "Limit": 100,
    }
    for _ in range(PRIOR_PAGES):
        response = aws.table().query(**kwargs)
        found.extend(_resolved(response.get("Items", []), crash_id, MAX_PRIOR - len(found)))
        if len(found) == MAX_PRIOR or "LastEvaluatedKey" not in response:
            break
        kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]
    return found


def _resolved(items: list[dict[str, Any]], crash_id: str, wanted: int) -> list[PriorIncident]:
    found: list[PriorIncident] = []
    for raw in items:
        item = from_ddb(raw)
        resolution = item.get("resolution") or {}
        if item.get("status") != Status.RESOLVED.value or item.get("crash_id") == crash_id:
            continue
        found.append(
            PriorIncident(
                crash_id=item["crash_id"],
                fix_commit=str(resolution.get("fix_commit", "unknown")),
                fix_summary=str(resolution.get("fix_summary", "")),
                resolved_at=item.get("resolved_at"),
                postmortem_s3_uri=item.get("postmortem_s3_uri"),
            )
        )
        if len(found) == wanted:
            break
    return found


REUSABLE_STATUSES = {Status.DIAGNOSED.value, Status.AWAITING_FIX.value}


@tracer.capture_method
def reusable_diagnosis(crash_id: str, fingerprint_value: str) -> DiagnosisResult | None:
    """A recent agent diagnosis of the same unresolved bug, so a crash storm costs one model call.

    Resolved crashes are never reused: a recurrence after a fix deserves a fresh look.
    """
    minutes = int(os.environ.get("BTM_DIAGNOSIS_REUSE_MINUTES", "30"))
    if minutes <= 0:
        return None
    cutoff = utc_now_iso(datetime.now(UTC) - timedelta(minutes=minutes))
    response = aws.table().query(
        IndexName="FingerprintIndex",
        KeyConditionExpression=Key("fingerprint").eq(fingerprint_value) & Key("created_at").gte(cutoff),
        ScanIndexForward=False,
        Limit=25,
    )
    for raw in response.get("Items", []):
        if raw.get("crash_id") == crash_id or raw.get("status") not in REUSABLE_STATUSES:
            continue
        source = aws.table().get_item(Key=crash_key(str(raw["crash_id"]))).get("Item") or {}
        diagnosis = from_ddb(source.get("diagnosis"))
        if isinstance(diagnosis, dict) and diagnosis.get("diagnosis_source") == DiagnosisSource.AGENT.value:
            return DiagnosisResult.model_validate(diagnosis)
    return None


def _result(
    crash_id: str,
    snapshot: CrashSnapshot,
    diagnosis: AgentDiagnosis,
    source: DiagnosisSource,
    *,
    run: AgentRun | None,
    prior: list[PriorIncident],
    latency_ms: int,
    agent_error: str | None,
    edits_source: Literal["AGENT", "RULES"] | None,
) -> DiagnosisResult:
    return DiagnosisResult(
        crash_id=crash_id,
        diagnosis_source=source,
        summary=diagnosis.summary,
        root_cause=diagnosis.root_cause,
        category=diagnosis.category,
        confidence=diagnosis.confidence,
        suspected_file=diagnosis.suspected_file,
        suspected_function=diagnosis.suspected_function,
        suspected_line=diagnosis.suspected_line,
        suggested_fix=diagnosis.suggested_fix,
        fix_edits=diagnosis.fix_edits,
        fix_edits_source=edits_source,
        fix_patch=render_edits(diagnosis.fix_edits, snapshot.exception.frames),
        matched_runbook_uri=diagnosis.matched_runbook_uri,
        citations=run.citations if run else [],
        runbook_ids=diagnosis.runbook_ids,
        replay_notes=diagnosis.replay_notes,
        prior_incidents=prior,
        replay_command=f"btm replay {crash_id} --target {DEFAULT_REPLAY_TARGET}",
        model_id=os.environ.get("BTM_MODEL_ID") if source is DiagnosisSource.AGENT else None,
        kb_min_score=float(os.environ.get("BTM_KB_MIN_SCORE", "0.40")),
        latency_ms=latency_ms,
        usage=run.usage if run else None,
        agent_error=agent_error,
    )


@tracer.capture_method
def diagnose(crash_id: str, mode: str, agent_error: str | None) -> DiagnosisResult:
    item, snapshot = _load(crash_id)
    prior = prior_incidents(crash_id, item["fingerprint"])
    started = time.perf_counter()
    if mode == "agent":
        reused = reusable_diagnosis(crash_id, item["fingerprint"])
        if reused is not None:
            metrics.add_metric(name="DiagnosisReused", unit=MetricUnit.Count, value=1)
            return reused.model_copy(
                update={
                    "crash_id": crash_id,
                    "prior_incidents": prior,
                    "replay_command": f"btm replay {crash_id} --target {DEFAULT_REPLAY_TARGET}",
                    "reused_from": reused.reused_from or reused.crash_id,
                    "latency_ms": int((time.perf_counter() - started) * 1000),
                    "usage": None,
                }
            )
    run: AgentRun | None = None
    edits_source: Literal["AGENT", "RULES"] | None
    if mode == "agent":
        run = run_agent(
            snapshot,
            prior,
            retriever=aws.client("bedrock-agent-runtime"),
            kb_id=os.environ["BTM_KB_ID"],
            model_id=os.environ["BTM_MODEL_ID"],
            min_score=float(os.environ.get("BTM_KB_MIN_SCORE", "0.40")),
            top_k=int(os.environ.get("BTM_KB_TOP_K", "5")),
            max_tokens=int(os.environ.get("BTM_AGENT_MAX_TOKENS", "2048")),
        )
        diagnosis, source = run.diagnosis, DiagnosisSource.AGENT
        edits_source = "AGENT" if diagnosis.fix_edits else None
        if not diagnosis.fix_edits:
            # The model found the cause but no applicable edit: borrow the rule's validated edit
            # only when the rule independently agrees on the category.
            borrowed = rule_edits(snapshot, diagnosis.category)
            if borrowed:
                diagnosis = diagnosis.model_copy(update={"fix_edits": borrowed})
                edits_source = "RULES"
                metrics.add_metric(name="FixEditFromRules", unit=MetricUnit.Count, value=1)
        if run.redacted:
            metrics.add_metric(name="DiagnosisRedacted", unit=MetricUnit.Count, value=1)
        if run.retrieval_throttled:
            metrics.add_metric(name="RetrievalThrottled", unit=MetricUnit.Count, value=1)
        if run.dropped_edits:
            metrics.add_metric(name="FixEditDropped", unit=MetricUnit.Count, value=run.dropped_edits)
    else:
        diagnosis, source = fallback_diagnosis(snapshot), DiagnosisSource.FALLBACK_RULES
        edits_source = "RULES" if diagnosis.fix_edits else None
    latency_ms = int((time.perf_counter() - started) * 1000)
    return _result(
        crash_id,
        snapshot,
        diagnosis,
        source,
        run=run,
        prior=prior,
        latency_ms=latency_ms,
        agent_error=agent_error,
        edits_source=edits_source,
    )


@logger.inject_lambda_context(log_event=False, clear_state=True)
@tracer.capture_lambda_handler
@metrics.log_metrics(capture_cold_start_metric=True)
def handler(event: dict[str, Any], context: LambdaContext) -> dict[str, Any]:
    crash_id = str(event["crash_id"])
    logger.append_keys(crash_id=crash_id)
    tracer.put_annotation(key="crash_id", value=crash_id)
    mode = "fallback" if event.get("mode") == "fallback" else "agent"
    agent_error = event.get("agent_error")
    result = diagnose(crash_id, mode, str(agent_error) if agent_error else None)
    transition(
        aws.table(),
        crash_id,
        allowed_from=[Status.PII_VERIFIED],
        to=Status.DIAGNOSED,
        actor="btm-diagnose-agent",
        set_fields={
            "diagnosis": result.model_dump(mode="json"),
            "diagnosis_source": result.diagnosis_source.value,
        },
    )
    metrics.add_metric(
        name=f"Diagnosis{result.diagnosis_source.value.title().replace('_', '')}", unit=MetricUnit.Count, value=1
    )
    logger.info(
        "diagnosed",
        extra={
            "crash_id": crash_id,
            "source": result.diagnosis_source.value,
            "category": result.category.value,
            "confidence": result.confidence,
        },
    )
    return {
        "crash_id": crash_id,
        "diagnosis_source": result.diagnosis_source.value,
        "category": result.category.value,
        "confidence": result.confidence,
        "citations_count": len(result.citations),
    }
