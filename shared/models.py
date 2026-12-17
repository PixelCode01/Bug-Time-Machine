from __future__ import annotations

import re
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from shared.constants import (
    CRASH_ID_RE,
    MAX_EXC_MESSAGE,
    MAX_FRAMES,
    MAX_LEDGER,
    Category,
    DiagnosisSource,
    RedactionKind,
    ScenarioId,
    Status,
)

GIT_SHA_RE = re.compile(r"^(?:[0-9a-f]{7,40}|unknown)$")
COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")

JsonDict = dict[str, JsonValue]

HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ServiceInfo(_Strict):
    name: str
    version: str
    git_sha: str
    environment: Literal["local-docker", "local", "ci"]
    python_version: str

    @field_validator("git_sha")
    @classmethod
    def _sha(cls, value: str) -> str:
        if not GIT_SHA_RE.fullmatch(value):
            raise ValueError("git_sha must be 7-40 lowercase hex chars or 'unknown'")
        return value


class RequestInfo(_Strict):
    method: HttpMethod
    path: str
    route_template: str
    query: dict[str, str | list[str]] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    body: JsonValue = None
    body_encoding: Literal["json", "form", "text", "none"] = "none"
    client_ip: str

    @field_validator("headers")
    @classmethod
    def _lower_keys(cls, value: dict[str, str]) -> dict[str, str]:
        if any(k != k.lower() for k in value):
            raise ValueError("header keys must be lowercase")
        return value


class ResponseInfo(_Strict):
    status_code: int


class Frame(_Strict):
    file: str
    line: int
    function: str
    code: str
    in_app: bool
    context_before: list[str] = Field(default_factory=list)
    context_after: list[str] = Field(default_factory=list)


class ExceptionInfo(_Strict):
    type: str
    message: str = Field(max_length=MAX_EXC_MESSAGE)
    traceback_text: str
    frames: list[Frame] = Field(max_length=MAX_FRAMES)


class Redaction(_Strict):
    path: str
    kind: RedactionKind


class ScrubInfo(_Strict):
    scrubber_version: str
    redaction_count: int = Field(ge=0)
    redactions: list[Redaction] = Field(max_length=MAX_LEDGER)


class CrashReport(_Strict):
    """Body of POST /crashes: a crash already scrubbed by Layer 1."""

    schema_version: Literal["1.0"]
    captured_at: str
    service: ServiceInfo
    request: RequestInfo
    response: ResponseInfo
    exception: ExceptionInfo
    scrub: ScrubInfo
    scenario_id: ScenarioId | None = None


class CrashSnapshot(CrashReport):
    """Object stored at crashes/<crash_id>.json."""

    crash_id: str
    ingested_at: str
    fingerprint: str = Field(pattern=r"^[0-9a-f]{16}$")

    @field_validator("crash_id")
    @classmethod
    def _crash_id(cls, value: str) -> str:
        if not CRASH_ID_RE.fullmatch(value):
            raise ValueError("invalid crash_id")
        return value


class PriceEvidence(_Strict):
    version: str
    total: str
    discount: str
    gst: str
    currency: str

    def prices(self) -> dict[str, str]:
        return self.model_dump(exclude={"version"})


class ReplayEvidence(_Strict):
    receipt: PriceEvidence | None = None
    passed: bool
    target: str
    before_status: int | None = None
    after_status: int
    duration_ms: int = Field(ge=0)
    replayed_at: str

    @model_validator(mode="after")
    def _consistent(self) -> ReplayEvidence:
        if self.passed and not 200 <= self.after_status < 300:
            raise ValueError("a passing replay must have a 2xx response")
        return self


class ResolveRequest(_Strict):
    fix_commit: str
    fix_summary: str = Field(min_length=1, max_length=500)
    resolved_by: str = Field(min_length=1, max_length=64)
    replay: ReplayEvidence

    @field_validator("fix_commit")
    @classmethod
    def _commit(cls, value: str) -> str:
        if not COMMIT_RE.fullmatch(value):
            raise ValueError("fix_commit must be 7-40 lowercase hex chars")
        return value


class ResolutionOutput(_Strict):
    crash_id: str
    fix_commit: str
    fix_summary: str
    resolved_by: str
    replay: ReplayEvidence
    accepted_at: str


class FixEdit(_Strict):
    file: str
    old: str = Field(min_length=1)
    new: str = Field(max_length=600)


class AgentDiagnosis(BaseModel):
    """What the model must fill in; tolerant of extra keys."""

    model_config = ConfigDict(extra="ignore")

    summary: str = Field(min_length=10, max_length=280)
    root_cause: str = Field(min_length=20, max_length=1000)
    category: Category
    confidence: float = Field(ge=0.0, le=1.0)
    suspected_file: str
    suspected_function: str
    suspected_line: int = Field(ge=1)
    suggested_fix: str = Field(max_length=600)
    fix_edits: list[FixEdit] = Field(default_factory=list, max_length=3)
    matched_runbook_uri: str | None = None
    cited_s3_uris: list[str] = Field(default_factory=list, max_length=5)
    runbook_ids: list[str] = Field(default_factory=list)
    replay_notes: str = Field(default="", max_length=600)


class Citation(_Strict):
    s3_uri: str
    title: str
    runbook_id: str | None
    score: float
    excerpt: str = Field(max_length=300)


class PriorIncident(_Strict):
    crash_id: str
    fix_commit: str
    fix_summary: str
    resolved_at: str | None
    postmortem_s3_uri: str | None


class Usage(_Strict):
    input_tokens: int
    output_tokens: int


class DiagnosisResult(_Strict):
    schema_version: Literal["1.0"] = "1.0"
    crash_id: str
    diagnosis_source: DiagnosisSource
    summary: str
    root_cause: str
    category: Category
    confidence: float = Field(ge=0.0, le=1.0)
    suspected_file: str
    suspected_function: str
    suspected_line: int
    suggested_fix: str
    fix_edits: list[FixEdit]
    fix_edits_source: Literal["AGENT", "RULES"] | None = None
    fix_patch: str
    matched_runbook_uri: str | None
    citations: list[Citation]
    runbook_ids: list[str]
    replay_notes: str
    prior_incidents: list[PriorIncident]
    replay_command: str
    model_id: str | None
    kb_min_score: float
    latency_ms: int
    usage: Usage | None
    agent_error: str | None
    reused_from: str | None = None


class CrashListItem(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    crash_id: str
    status: Status
    created_at: str
    updated_at: str
    service_name: str
    route: str
    exception_type: str
    diagnosis_source: DiagnosisSource | None = None
    scenario_id: str | None = None
    fingerprint: str


class ApiErrorBody(_Strict):
    code: str
    message: str
    request_id: str


class ApiError(_Strict):
    error: ApiErrorBody
