"""Strands agent that diagnoses a crash with runbooks retrieved from the Bedrock KB."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from botocore.config import Config
from botocore.exceptions import ClientError
from pydantic import ValidationError
from strands import Agent, ModelRetryStrategy, tool
from strands.models import ModelCapabilities, ModelInfo
from strands.models.bedrock import BedrockModel
from strands.types.agent import Limits
from strands.types.exceptions import ModelThrottledException, StructuredOutputException

from diagnose_agent.prompts import SYSTEM_PROMPT, build_prompt
from shared.constants import REGION
from shared.detector import detect_text
from shared.edits import validate_edit
from shared.ids import innermost_app_frame
from shared.models import AgentDiagnosis, Citation, CrashSnapshot, PriorIncident, Usage
from shared.scrubber import ScrubLedger, scrub_text

MAX_SEARCH_CALLS = 3
# Strands' default throttle retry sleeps 4+8+16+32+64 s, longer than the 120 s Lambda timeout,
# so a throttled run would time out instead of failing fast. Keep the in-Lambda retry short
# (2 s, 4 s) and let the state machine's jittered BedrockThrottledError retry do the rest.
THROTTLE_RETRY = {"max_attempts": 3, "initial_delay": 2, "max_delay": 8}
# Hard cost and runaway caps for one diagnosis. Without them Strands retries invalid
# structured output without bound, and a model that keeps calling tools runs until the
# Lambda timeout. A run that hits a cap returns no structured output, which becomes
# DiagnosisAgentError and then the rule-based fallback.
AGENT_LIMITS: Limits = {"turns": 8, "total_tokens": 80_000, "structured_output_attempts": 2}
MAX_PASSAGE_CHARS = 1200
THROTTLE_CODES = {"ThrottlingException", "TooManyRequestsException", "ServiceUnavailableException"}


class BedrockThrottledError(Exception):
    """Name matched by the state machine's Retry on DiagnoseWithAgent."""


class DiagnosisAgentError(Exception):
    pass


@dataclass
class RetrievedDoc:
    s3_uri: str
    doc_id: str | None
    score: float
    text: str


@dataclass
class SearchLedger:
    calls: int = 0
    docs: dict[str, RetrievedDoc] = field(default_factory=dict)
    throttled: bool = False


class Retriever(Protocol):
    def retrieve(self, **kwargs: Any) -> dict[str, Any]: ...


def _doc_id(result: dict[str, Any]) -> str | None:
    metadata = result.get("metadata") or {}
    value = metadata.get("doc_id")
    return str(value) if value else None


def make_search_tool(client: Retriever, kb_id: str, *, min_score: float, top_k: int, ledger: SearchLedger) -> Any:
    @tool
    def search_runbooks(query: str, top_k: int = top_k) -> dict[str, Any]:
        """Search the team's runbooks and past post-mortems in the knowledge base.

        Args:
            query: Error signature, exception message and function names to search for.
            top_k: Maximum number of passages to return (1-5).
        """
        if ledger.calls >= MAX_SEARCH_CALLS:
            return {"error": "search budget exhausted", "results": []}
        ledger.calls += 1
        try:
            response = client.retrieve(
                knowledgeBaseId=kb_id,
                retrievalQuery={"text": query[:1000]},
                retrievalConfiguration={"vectorSearchConfiguration": {"numberOfResults": max(1, min(int(top_k), 5))}},
            )
        except ClientError as err:
            if err.response.get("Error", {}).get("Code") in THROTTLE_CODES:
                ledger.throttled = True
                return {"error": "retrieval throttled", "results": []}
            return {"error": "retrieval failed", "results": []}
        results = []
        for item in response.get("retrievalResults", []):
            score = float(item.get("score", 0.0))
            uri = item.get("location", {}).get("s3Location", {}).get("uri")
            if not uri or score < min_score:
                continue
            doc = RetrievedDoc(
                s3_uri=uri,
                doc_id=_doc_id(item),
                score=round(score, 4),
                text=str(item.get("content", {}).get("text", ""))[:MAX_PASSAGE_CHARS],
            )
            known = ledger.docs.get(uri)
            if known is None or known.score < doc.score:
                ledger.docs[uri] = doc
            results.append({"s3_uri": doc.s3_uri, "doc_id": doc.doc_id, "score": doc.score, "text": doc.text})
        return {"results": results}

    return search_runbooks


def _error_code(err: ClientError) -> str:
    return str(err.response.get("Error", {}).get("Code", ""))


def _in_chain[E: BaseException](err: BaseException, kind: type[E]) -> E | None:
    """Strands wraps model errors raised inside its event loop (EventLoopException), so look
    through ``__cause__``/``__context__`` for the original."""
    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen:
        if isinstance(current, kind):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


# "Too many tokens per day" is a daily quota (0 on a new account), not a burst: retrying in seconds can't work.
# Seen live: every diagnose ran ~13 s (up to 25 s) and Step Functions retried it, so each crash held Lambda
# concurrency for ~40 s and starved ingest during a storm. Fail fast to the rule-based diagnosis instead, and
# skip the model for a while in this container.
DAILY_QUOTA_MARK = "per day"
QUOTA_SKIP_S = 600.0
_skip_model_until = 0.0


class _BurstOnlyRetry(ModelRetryStrategy):
    """Retry throttling bursts, but not a daily quota: waiting seconds can't help (seen live: up to 25 s lost
    per diagnosis in a fresh container, so a demo's `btm fix` ran before any diagnosis existed)."""

    def is_retryable(self, exception: Exception) -> bool:
        return super().is_retryable(exception) and DAILY_QUOTA_MARK not in str(exception)


def _daily_quota_error(err: Exception) -> DiagnosisAgentError:
    global _skip_model_until
    _skip_model_until = time.monotonic() + QUOTA_SKIP_S
    return DiagnosisAgentError("Bedrock daily token quota exhausted")


def _classify(err: Exception) -> Exception:
    """Map whatever the agent raised to the two errors the state machine knows about."""
    if DAILY_QUOTA_MARK in str(err):
        return _daily_quota_error(err)
    if _in_chain(err, ModelThrottledException) is not None:
        return BedrockThrottledError(str(err))
    client_error = _in_chain(err, ClientError)
    if client_error is not None:
        code = _error_code(client_error)
        if code in THROTTLE_CODES:
            return BedrockThrottledError(str(err))
        return DiagnosisAgentError(f"ClientError: {code}")
    if _in_chain(err, ValidationError) or _in_chain(err, StructuredOutputException):
        return DiagnosisAgentError("structured output failed validation")
    return DiagnosisAgentError(f"agent failed: {type(err).__name__}")


def build_agent(model_id: str, max_tokens: int, search_tool: Any, *, strict_output: bool = True) -> Agent:
    extra: dict[str, Any] = {}
    if not strict_output:
        # Neither a forced tool choice nor native constrained output: the model is offered the
        # output tool ("auto"), which every Converse model accepts. Pydantic still validates it.
        extra["model_info"] = ModelInfo(
            capabilities=ModelCapabilities(forced_tool_choice=False, native_structured_output=False)
        )
    model = BedrockModel(
        model_id=model_id,
        region_name=REGION,
        temperature=0.1,
        max_tokens=max_tokens,
        boto_client_config=Config(read_timeout=60, retries={"mode": "standard", "max_attempts": 3}),
        **extra,
    )
    return Agent(
        model=model,
        tools=[search_tool],
        system_prompt=SYSTEM_PROMPT,
        callback_handler=None,
        retry_strategy=_BurstOnlyRetry(**THROTTLE_RETRY),
    )


@dataclass
class AgentRun:
    diagnosis: AgentDiagnosis
    citations: list[Citation]
    usage: Usage | None
    redacted: bool
    dropped_edits: int
    retrieval_throttled: bool


def _usage(result: Any) -> Usage | None:
    usage = getattr(getattr(result, "metrics", None), "accumulated_usage", None)
    if not isinstance(usage, dict):
        return None
    return Usage(input_tokens=int(usage.get("inputTokens", 0)), output_tokens=int(usage.get("outputTokens", 0)))


def _title(doc: RetrievedDoc) -> str:
    for line in doc.text.splitlines():
        if line.startswith("# "):
            return line[2:].strip()[:200]
    return doc.s3_uri.rsplit("/", 1)[-1]


def _excerpt(text: str) -> str:
    flat = re.sub(r"\s+", " ", text).strip()
    return flat[:297] + "..." if len(flat) > 300 else flat


def _redact_strings(diagnosis: AgentDiagnosis) -> tuple[AgentDiagnosis, bool]:
    ledger = ScrubLedger()
    changed = False
    updates: dict[str, Any] = {}
    for name in ("summary", "root_cause", "suggested_fix", "replay_notes"):
        value = getattr(diagnosis, name)
        if detect_text(value):
            updates[name] = scrub_text(value, f"$.{name}", ledger)
            changed = True
    edits = []
    for edit in diagnosis.fix_edits:
        if detect_text(edit.new):
            changed = True
            edits.append(edit.model_copy(update={"new": scrub_text(edit.new, "$.edit", ledger)}))
        else:
            edits.append(edit)
    updates["fix_edits"] = edits
    return diagnosis.model_copy(update=updates), changed


def post_validate(
    diagnosis: AgentDiagnosis, snapshot: CrashSnapshot, ledger: SearchLedger
) -> tuple[AgentDiagnosis, list[Citation], bool, int]:
    """Enforce the citation, frame and edit rules the model cannot be trusted with."""
    confidence = diagnosis.confidence
    cited = [uri for uri in dict.fromkeys(diagnosis.cited_s3_uris) if uri in ledger.docs]
    matched = diagnosis.matched_runbook_uri
    if matched not in ledger.docs:
        matched = cited[0] if cited else None
    if matched and matched not in cited:
        cited.insert(0, matched)
    if not cited:
        confidence = min(confidence, 0.5)

    frames = snapshot.exception.frames
    updates: dict[str, Any] = {}
    if diagnosis.suspected_file not in {f.file for f in frames}:
        frame = innermost_app_frame(frames)
        if frame:
            updates.update(suspected_file=frame.file, suspected_function=frame.function, suspected_line=frame.line)
        confidence = min(confidence, 0.4)

    valid_edits = [e for e in diagnosis.fix_edits if validate_edit(e, frames) is None]
    dropped = len(diagnosis.fix_edits) - len(valid_edits)
    if diagnosis.fix_edits and not valid_edits:
        confidence = min(confidence, 0.5)

    citations = [
        Citation(
            s3_uri=uri,
            title=_title(ledger.docs[uri]),
            runbook_id=ledger.docs[uri].doc_id,
            score=ledger.docs[uri].score,
            excerpt=_excerpt(ledger.docs[uri].text),
        )
        for uri in cited[:5]
    ]
    cleaned = diagnosis.model_copy(
        update={
            **updates,
            "confidence": round(confidence, 3),
            "cited_s3_uris": [c.s3_uri for c in citations],
            "matched_runbook_uri": matched,
            "fix_edits": valid_edits,
        }
    )
    cleaned, redacted = _redact_strings(cleaned)
    return cleaned, citations, redacted, dropped


def run_agent(
    snapshot: CrashSnapshot,
    prior: list[PriorIncident],
    *,
    retriever: Retriever,
    kb_id: str,
    model_id: str,
    min_score: float,
    top_k: int,
    max_tokens: int,
) -> AgentRun:
    if time.monotonic() < _skip_model_until:
        raise DiagnosisAgentError("Bedrock daily token quota exhausted (model skipped for a few minutes)")
    prompt = build_prompt(snapshot, prior)
    ledger = SearchLedger()

    def invoke(strict: bool) -> Any:
        search = make_search_tool(retriever, kb_id, min_score=min_score, top_k=top_k, ledger=ledger)
        agent = build_agent(model_id, max_tokens, search, strict_output=strict)
        return agent(prompt, structured_output_model=AgentDiagnosis, limits=AGENT_LIMITS)

    try:
        try:
            result = invoke(strict=True)
        except Exception as err:
            client_error = _in_chain(err, ClientError)
            if client_error is None or _error_code(client_error) != "ValidationException":
                raise
            # Bedrock can reject a forced tool choice or native structured output for a
            # model or schema, worded in a way the SDK does not recognise. One retry with
            # the plain "auto" mechanism keeps the agent in the loop instead of dropping
            # every crash to the rules.
            ledger = SearchLedger()
            result = invoke(strict=False)
    except Exception as err:
        raise _classify(err) from err
    raw = getattr(result, "structured_output", None)
    if not isinstance(raw, AgentDiagnosis):
        reason = str(getattr(result, "stop_reason", "") or "")
        detail = f" ({reason})" if reason.startswith("limit_") else ""
        raise DiagnosisAgentError(f"agent returned no structured output{detail}")
    diagnosis, citations, redacted, dropped = post_validate(raw, snapshot, ledger)
    return AgentRun(diagnosis, citations, _usage(result), redacted, dropped, ledger.throttled)
