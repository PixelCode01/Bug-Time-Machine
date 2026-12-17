#!/usr/bin/env python3
"""One-command AWS operator for Bug Time Machine (one region: BTM_REGION, default ap-southeast-2).

    python scripts/btm_aws.py all          # preflight → bundle → bootstrap → deploy → seed → configure → smoke
    python scripts/btm_aws.py access       # read-only: Anthropic form + Bedrock quotas granted yet?
    python scripts/btm_aws.py wait         # re-check `access` every 30 min until ready (--every N)
    python scripts/btm_aws.py preflight    # read-only checks + model selection (one tiny converse call)
    python scripts/btm_aws.py deploy       # bundle + bootstrap (if needed) + cdk deploy
    python scripts/btm_aws.py seed         # upload runbooks, ingest, measure retrieval, tune the relevance floor
    python scripts/btm_aws.py configure    # write ~/.config/btm/config.toml from the stack outputs and secret
    python scripts/btm_aws.py smoke        # live: PII canary must be blocked, a real bug must reach AWAITING_FIX
    python scripts/btm_aws.py status       # stack outputs and the choices saved in .btm/aws-state.json
    python scripts/btm_aws.py report       # measured numbers for the writeup (read-only table scan)
    python scripts/btm_aws.py reset --yes      # empty the crash history before recording (stack stays)
    python scripts/btm_aws.py teardown --yes

Every step is safe to re-run. Choices made along the way (model id, relevance floor) are kept
in .btm/aws-state.json and reused by later steps. Secrets are never printed.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "cli"))

from shared.constants import REGION  # noqa: E402

STACK = "BtmStack"
TITAN = "amazon.titan-embed-text-v2:0"
OUTPUTS_FILE = ROOT / "cdk-outputs.json"
STATE_FILE = ROOT / ".btm" / "aws-state.json"
CDK_JSON = ROOT / "cdk.json"
FLOOR_MIN = 0.30
CALIBRATION_QUERIES = {
    "RB-001": "TypeError unsupported operand type(s) for *: 'decimal.Decimal' and 'float' apply_coupon",
    "RB-002": "KeyError 'x-pg-signature' handle_payment_webhook webhook.verify ping",
    "RB-003": "decimal.InvalidOperation ConversionSyntax parse_refund_amount ₹1,299.00",
}
# A query is answered correctly by its runbook or by the post-mortem of the same bug class.
ACCEPTABLE_DOCS = {
    "RB-001": {"RB-001", "PM-2025-031"},
    "RB-002": {"RB-002", "PM-2025-044"},
    "RB-003": {"RB-003"},
}

ClientFactory = Callable[[str], Any]
Runner = Callable[[Sequence[str], dict[str, str]], int]
Sleeper = Callable[[float], None]


class StepFailedError(Exception):
    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


def _error_code(err: Exception) -> str:
    response = getattr(err, "response", None)
    if isinstance(response, dict):
        return str(response.get("Error", {}).get("Code", ""))
    return ""


MODEL_ACCESS_HINT = f"Enable model access in the Bedrock console for {REGION}, then re-run preflight"
VERIFICATION_HINT = (
    "AWS account verification is still in progress (new accounts: up to 2 days). Nothing is wrong with BTM: "
    "check Billing → Payment methods, wait, then re-run the same command; it resumes where it stopped"
)
HINTS: list[tuple[str, str]] = [
    ("PendingVerification", VERIFICATION_HINT),
    ("verification is in progress", VERIFICATION_HINT),
    ("OptInRequired", VERIFICATION_HINT),
    ("not yet been verified", VERIFICATION_HINT),
    (
        "service control policy",
        f"An organisation policy (SCP) blocks this call in {REGION}. AWS project accounts are single-region: "
        "use the project's region (BTM_REGION=<region>) or ask the account owner",
    ),
    ("ExpiredToken", "AWS credentials expired: `aws login --profile btm` (or refresh SSO / keys)"),
    ("UnrecognizedClient", "AWS credentials are invalid for this account: check AWS_PROFILE / keys"),
    (
        "use case",
        "Bedrock console (your BTM region) → Model access → request the Claude model and submit the use-case form",
    ),
    ("AccessDeniedException", MODEL_ACCESS_HINT),
    ("model identifier is invalid", "That model id is not offered here; preflight will try the next candidate"),
    ("Could not connect", f"Endpoint unreachable: confirm region {REGION} and network/proxy settings"),
    ("unable to assume role", "IAM propagation delay for the KB role: wait 60 s and run `deploy` again"),
    ("bootstrap", f"Run `python scripts/btm_aws.py deploy` again; it bootstraps {REGION} first"),
    ("No module named", "Lambda dependencies missing: `python scripts/build_lambdas.py` then deploy"),
]


def hint_for(text: str) -> str:
    for needle, hint in HINTS:
        if needle.lower() in text.lower():
            return hint
    return ""


# ---------------------------------------------------------------- state


def load_state() -> dict[str, Any]:
    if STATE_FILE.exists():
        return dict(json.loads(STATE_FILE.read_text()))
    return {}


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


def load_outputs() -> dict[str, str]:
    if not OUTPUTS_FILE.exists():
        raise StepFailedError("cdk-outputs.json not found", "run `python scripts/btm_aws.py deploy` first")
    return dict(json.loads(OUTPUTS_FILE.read_text())[STACK])


def cdk_context() -> dict[str, Any]:
    return dict(json.loads(CDK_JSON.read_text()).get("context", {}))


# ---------------------------------------------------------------- context


def say(message: str) -> None:
    print(message, flush=True)


def default_runner(command: Sequence[str], env: dict[str, str]) -> int:
    say(f"$ {' '.join(command)}")
    return subprocess.run(list(command), cwd=ROOT, env={**os.environ, **env}, check=False).returncode


@dataclass
class Ctx:
    client: ClientFactory
    run: Runner = default_runner
    sleep: Sleeper = time.sleep
    state: dict[str, Any] = field(default_factory=load_state)
    poll_s: float = 10.0
    # Resolves the profile's credentials (aws login, SSO or keys) for child processes like cdk.
    credentials: Callable[[], dict[str, str]] | None = None

    def persist(self) -> None:
        save_state(self.state)


def boto_factory(profile: str | None) -> ClientFactory:
    import boto3
    from botocore.config import Config

    session: Any = boto3.session.Session(profile_name=profile, region_name=REGION)
    config = Config(retries={"mode": "standard", "max_attempts": 5})

    def make(service: str) -> Any:
        return session.client(service, region_name=REGION, config=config)

    return make


def default_profile() -> str | None:
    """AWS_PROFILE if set, else the `btm` profile when ~/.aws/config has one, else the SDK default."""
    if os.environ.get("AWS_PROFILE"):
        return os.environ["AWS_PROFILE"]
    config = Path(os.environ.get("AWS_CONFIG_FILE", Path.home() / ".aws" / "config"))
    try:
        return "btm" if "[profile btm]" in config.read_text() else None
    except OSError:
        return None


def session_env(profile: str | None) -> dict[str, str]:
    """Temporary credentials as environment variables, for the cdk CLI.

    The cdk CLI (Node.js) may not understand every profile type (for example `aws login`
    sessions), but every AWS SDK reads these variables. They go only into the child
    process environment: never printed, never written to disk.
    """
    import boto3

    frozen = boto3.session.Session(profile_name=profile, region_name=REGION).get_credentials()
    if frozen is None:
        return {}
    creds = frozen.get_frozen_credentials()
    env = {"AWS_ACCESS_KEY_ID": str(creds.access_key), "AWS_SECRET_ACCESS_KEY": str(creds.secret_key)}
    if creds.token:
        env["AWS_SESSION_TOKEN"] = str(creds.token)
    return env


# ---------------------------------------------------------------- preflight


def model_candidates(ctx: Ctx) -> list[str]:
    preferred = [str(cdk_context().get("btmModelId", "")), str(ctx.state.get("model_id", ""))]
    discovered: list[str] = []
    try:
        pages = ctx.client("bedrock").list_inference_profiles(typeEquals="SYSTEM_DEFINED", maxResults=1000)
        ids = [p["inferenceProfileId"] for p in pages.get("inferenceProfileSummaries", [])]
        claude = sorted((i for i in ids if "claude" in i and "sonnet" in i), reverse=True)
        for prefix in ("global.", "au.", "apac.", "in."):
            discovered += [i for i in claude if i.startswith(prefix)]
        discovered += sorted((i for i in ids if "nova-pro" in i), reverse=True)
    except Exception as err:  # discovery is best effort; the configured id is still tried
        say(f"  (could not list inference profiles: {_error_code(err) or err})")
    seen: dict[str, None] = {}
    for candidate in [*preferred, *discovered]:
        if candidate and candidate not in seen:
            seen[candidate] = None
    return list(seen)


def base_model_id(ctx: Ctx, model_id: str) -> str:
    if not model_id.startswith(("global.", "apac.", "au.", "in.", "jp.", "us.", "eu.")):
        return model_id
    profile = ctx.client("bedrock").get_inference_profile(inferenceProfileIdentifier=model_id)
    arns = [str(m["modelArn"]) for m in profile.get("models", [])]
    ids = {arn.split("foundation-model/", 1)[1] for arn in arns if "foundation-model/" in arn}
    if len(ids) != 1:
        raise StepFailedError(f"inference profile {model_id} maps to {sorted(ids) or 'no'} foundation models")
    return ids.pop()


def converse_ok(ctx: Ctx, model_id: str) -> str | None:
    """None when the model answers; otherwise the error text."""
    try:
        response = ctx.client("bedrock-runtime").converse(
            modelId=model_id,
            messages=[{"role": "user", "content": [{"text": "Reply with exactly: OK"}]}],
            inferenceConfig={"maxTokens": 5, "temperature": 0},
        )
    except Exception as err:
        return f"{_error_code(err)}: {err}"
    text = response["output"]["message"]["content"][0].get("text", "")
    return None if "OK" in text.upper() else f"unexpected reply {text!r}"


SECRET_NAME = "btm/api-token"


def clear_pending_secret(ctx: Ctx) -> bool:
    """Purge a `btm/api-token` left scheduled for deletion by an earlier teardown.

    Secrets Manager keeps deleted secrets for a recovery window, and creating one with the
    same name during that window fails the deploy.
    """
    secrets = ctx.client("secretsmanager")
    try:
        described = secrets.describe_secret(SecretId=SECRET_NAME)
    except Exception as err:
        if _error_code(err) == "ResourceNotFoundException":
            return False
        raise
    if not described.get("DeletedDate"):
        return False
    secrets.delete_secret(SecretId=SECRET_NAME, ForceDeleteWithoutRecovery=True)
    say(f"  ✓ purged {SECRET_NAME} left pending deletion by an earlier teardown")
    return True


EMBEDDINGS_QUOTA_MARK = "Titan Text Embeddings V2"


def wait_for_access(ctx: Ctx, every_minutes: float, max_hours: float = 48.0) -> list[str]:
    """Re-run the read-only access check until Bedrock is ready (or max_hours pass)."""
    deadline = time.monotonic() + max_hours * 3600
    while True:
        problems = access(ctx)
        # The agent diagnoses without the Knowledge Base when retrieval fails (no citations), so only the
        # reasoning model blocks the upgrade; Titan (embeddings) adds citations whenever it arrives.
        blocking = [p for p in problems if EMBEDDINGS_QUOTA_MARK not in p]
        if not blocking:
            if problems:
                say("\a✓ the reasoning model is ready; runbook citations follow once the Titan quota lands")
            else:
                say("\a✓ Bedrock is ready")
            return blocking
        if time.monotonic() >= deadline:
            return problems
        say(f"  next check in {every_minutes:.0f} min (Ctrl+C to stop)")
        ctx.sleep(every_minutes * 60)


def access(ctx: Ctx) -> list[str]:
    """Read-only: is Bedrock usable yet (Anthropic form, model quotas)? Creates and invokes nothing."""
    say(f"▶ Bedrock access in {REGION} (read-only)")
    candidates = model_candidates(ctx)
    problems = bedrock_readiness(ctx, candidates[0]) if candidates else ["no model candidates found"]
    say(
        "  ✓ ready: run `make aws` (or `preflight` + `seed` to upgrade a degraded deploy)"
        if not problems
        else f"  {len(problems)} item(s) still pending at AWS"
    )
    return problems


def preflight(ctx: Ctx) -> dict[str, Any]:
    say("▶ preflight (read-only, plus one 5-token model call)")
    try:
        identity = ctx.client("sts").get_caller_identity()
    except Exception as err:
        raise StepFailedError(f"no usable AWS credentials ({_error_code(err) or err})", hint_for(str(err))) from err
    account = str(identity["Account"])
    say(f"  ✓ account {account} · region {REGION}")

    models = ctx.client("bedrock").list_foundation_models(byOutputModality="EMBEDDING")
    titan = [m for m in models.get("modelSummaries", []) if m.get("modelId") == TITAN]
    if not titan or titan[0].get("modelLifecycle", {}).get("status") != "ACTIVE":
        raise StepFailedError(f"{TITAN} is not ACTIVE in {REGION}", "enable Titan Text Embeddings V2 in Model access")
    say(f"  ✓ {TITAN} active")

    candidates = model_candidates(ctx)
    readiness = bedrock_readiness(ctx, candidates[0]) if candidates else []
    ctx.state["bedrock_readiness"] = readiness

    failures: list[str] = []
    chosen = None
    for candidate in candidates:
        error = converse_ok(ctx, candidate)
        if error is None:
            chosen = candidate
            break
        failures.append(f"{candidate}: {error[:160]}")
        say(f"  · {candidate} unavailable ({error[:80]})")
    ctx.state["agent_degraded"] = chosen is None
    if chosen is None:
        detail = "; ".join(failures) or "no candidates"
        if not candidates:
            raise StepFailedError(f"no reasoning model answered: {detail}", hint_for(detail) or MODEL_ACCESS_HINT)
        # Deploy anyway: the pipeline's rule-based fallback diagnoses every crash, and the
        # agent starts working by itself once model access / quotas are granted.
        chosen = candidates[0]
        say(f"  ⚠ no model answered yet; deploying with {chosen} in DEGRADED mode (rule-based diagnoses)")
        for line in readiness or [hint_for(detail) or MODEL_ACCESS_HINT]:
            say(f"    fix: {line}")
    base = base_model_id(ctx, chosen)
    say(f"  ✓ model {chosen} (base {base})")

    try:
        ctx.client("s3vectors").list_vector_buckets(maxResults=1)
    except Exception as err:
        raise StepFailedError(
            f"S3 Vectors not reachable in {REGION} ({_error_code(err) or err})",
            hint_for(str(err)) or f"the KB needs S3 Vectors in {REGION}; pick a region that has it (BTM_REGION)",
        ) from err
    say("  ✓ S3 Vectors reachable")

    bootstrapped = True
    try:
        ctx.client("cloudformation").describe_stacks(StackName="CDKToolkit")
    except Exception as err:
        if "does not exist" not in str(err):
            raise
        bootstrapped = False
    bootstrap_note = "present" if bootstrapped else "missing (deploy will run it)"
    say(f"  {'✓' if bootstrapped else '·'} CDK bootstrap {bootstrap_note}")

    lambda_concurrency_note(ctx)
    clear_pending_secret(ctx)

    for tool in ("cdk", "docker"):
        say(f"  {'✓' if shutil.which(tool) else '⚠'} {tool} {'found' if shutil.which(tool) else 'not on PATH'}")

    ctx.state.update(account=account, model_id=chosen, model_base_id=base, bootstrapped=bootstrapped)
    ctx.persist()
    return ctx.state


LOW_CONCURRENCY = 50


def _quota_prefix(model_id: str) -> str:
    if model_id.startswith("global."):
        return "Global cross-region model inference"
    if "." in model_id.split(":")[0] and model_id.split(".")[0] in {"au", "apac", "in", "jp", "us", "eu"}:
        return "Cross-region model inference"
    return "On-demand model inference"


def bedrock_readiness(ctx: Ctx, model_id: str) -> list[str]:
    """Read-only: Anthropic use-case form and per-minute quotas. Returns the problems found.

    A new or managed account can have every Bedrock quota at 0: each call is then throttled,
    the agent falls back to rules and KB ingestion (Titan) fails. Better to say so up front.
    """
    problems: list[str] = []
    if "anthropic" in model_id:
        try:
            ctx.client("bedrock").get_use_case_for_model_access()
        except Exception as err:
            if _error_code(err) == "ResourceNotFoundException":
                problems.append(
                    "Anthropic use-case form not submitted: Bedrock console → Model catalog → the Claude model → "
                    "submit the use case (one time per account)"
                )
    try:
        quotas: list[dict[str, Any]] = []
        kwargs: dict[str, Any] = {"ServiceCode": "bedrock", "MaxResults": 100}
        while True:
            page = ctx.client("service-quotas").list_service_quotas(**kwargs)
            quotas += page.get("Quotas", [])
            if not page.get("NextToken"):
                break
            kwargs["NextToken"] = page["NextToken"]
    except Exception as err:
        say(f"  · Bedrock quotas unknown ({_error_code(err) or type(err).__name__})")
        return problems
    try:
        name = str(
            ctx.client("bedrock").get_foundation_model(modelIdentifier=base_model_id(ctx, model_id))["modelDetails"][
                "modelName"
            ]
        )
    except Exception:
        name = ""
    # Tokens and requests per minute are separate quotas, and either one at 0 blocks every call.
    wanted: list[tuple[str, str, int]] = []
    if name:
        wanted += [
            (f"{_quota_prefix(model_id)} tokens per minute for", name, 400_000),
            (f"{_quota_prefix(model_id)} requests per minute for", name, 50),
        ]
    wanted += [
        ("On-demand model inference tokens per minute for", "Titan Text Embeddings V2", 400_000),
        ("On-demand model inference requests per minute for", "Titan Text Embeddings V2", 100),
    ]
    for prefix, model_name, desired in wanted:
        match = next(
            (q for q in quotas if q["QuotaName"].startswith(prefix) and q["QuotaName"].endswith(model_name)), None
        )
        if match is None:
            continue
        if float(match.get("Value", 0)) <= 0:
            fix = (
                f"aws service-quotas request-service-quota-increase --service-code bedrock "
                f"--quota-code {match['QuotaCode']} --desired-value {desired}"
                if match.get("Adjustable")
                else "not adjustable in Service Quotas: open a support case (Service limit increase → Bedrock)"
            )
            problems.append(f"quota 0: {match['QuotaName']} ({match['QuotaCode']}); {fix}")
        else:
            say(f"  ✓ {match['QuotaName']}: {float(match['Value']):,.0f}")
    for problem in problems:
        say(f"  ⚠ {problem}")
    return problems


def lambda_concurrency_note(ctx: Ctx) -> int | None:
    """Warn (never fail) when the account's Lambda concurrency is low, as on many new accounts."""
    try:
        limit = int(ctx.client("lambda").get_account_settings()["AccountLimit"]["ConcurrentExecutions"])
    except Exception as err:
        say(f"  · Lambda concurrency unknown ({_error_code(err) or type(err).__name__})")
        return None
    if limit < LOW_CONCURRENCY:
        say(
            f"  ⚠ Lambda concurrency limit is {limit}. The demo works (throttled steps retry for about 90 s), "
            "but trigger scenarios one at a time. To raise it: Service Quotas → AWS Lambda → "
            "Concurrent executions → request 1000 (often approved within hours)."
        )
    else:
        say(f"  ✓ Lambda concurrency limit {limit}")
    ctx.state["lambda_concurrency"] = limit
    return limit


# ---------------------------------------------------------------- deploy


def cdk_env(ctx: Ctx) -> dict[str, str]:
    credentials = {}
    if ctx.credentials is not None and "AWS_ACCESS_KEY_ID" not in os.environ:
        credentials = ctx.credentials()
    return {
        **credentials,
        "CDK_DEFAULT_ACCOUNT": str(ctx.state["account"]),
        "CDK_DEFAULT_REGION": REGION,
        "AWS_REGION": REGION,
        "AWS_DEFAULT_REGION": REGION,
        "JSII_SILENCE_WARNING_UNTESTED_NODE_VERSION": "1",
    }


def deploy_command(ctx: Ctx) -> list[str]:
    command = [
        "cdk",
        "deploy",
        STACK,
        "--app",
        f"{sys.executable} infra/app.py",
        "--require-approval",
        "never",
        "--outputs-file",
        str(OUTPUTS_FILE.name),
        "-c",
        f"btmModelId={ctx.state['model_id']}",
        "-c",
        f"btmModelBaseId={ctx.state['model_base_id']}",
    ]
    if "kb_min_score" in ctx.state:
        command += ["-c", f"btmKbMinScore={ctx.state['kb_min_score']:.2f}"]
    alarm_email = os.environ.get("BTM_ALARM_EMAIL", "").strip()
    if alarm_email:
        command += ["-c", f"btmAlarmEmail={alarm_email}"]
    return command


def deploy(ctx: Ctx) -> None:
    if "model_id" not in ctx.state or "account" not in ctx.state:
        preflight(ctx)
    say("▶ bundling Lambdas (arm64 wheels)")
    if ctx.run([sys.executable, "scripts/build_lambdas.py"], {}) != 0:
        raise StepFailedError("Lambda bundling failed", "check network access to PyPI, then re-run")
    env = cdk_env(ctx)
    if not ctx.state.get("bootstrapped"):
        say("▶ cdk bootstrap")
        target = f"aws://{ctx.state['account']}/{REGION}"
        if ctx.run(["cdk", "bootstrap", target, "--app", f"{sys.executable} infra/app.py"], env) != 0:
            raise StepFailedError("cdk bootstrap failed", "needs permissions to create the CDKToolkit stack")
        ctx.state["bootstrapped"] = True
        ctx.persist()
    say("▶ cdk deploy (first run about 8-12 min)")
    if ctx.run(deploy_command(ctx), env) != 0:
        say("  deploy failed; retrying once after 60 s (covers IAM propagation for the KB role)")
        ctx.sleep(60)
        if ctx.run(deploy_command(ctx), env) != 0:
            raise StepFailedError(
                "cdk deploy failed twice",
                "read the first CREATE_FAILED event above; see ROLLOUT_GUIDE §3 for the matching one-line fix",
            )
    say(f"  ✓ deployed; outputs in {OUTPUTS_FILE.name}")


# ---------------------------------------------------------------- seed


def upload_runbooks(ctx: Ctx, bucket: str) -> int:
    s3 = ctx.client("s3")
    files = sorted(p for p in (ROOT / "runbooks").iterdir() if p.is_file())
    for path in files:
        content_type = "application/json" if path.name.endswith(".json") else "text/markdown"
        s3.upload_file(str(path), bucket, f"runbooks/{path.name}", ExtraArgs={"ContentType": content_type})
    return len(files)


def run_ingestion(ctx: Ctx, kb_id: str, ds_id: str, timeout_s: float = 900) -> dict[str, Any]:
    agent = ctx.client("bedrock-agent")
    for attempt in range(6):
        try:
            job = agent.start_ingestion_job(knowledgeBaseId=kb_id, dataSourceId=ds_id, description="btm seed")
            break
        except Exception as err:
            if _error_code(err) != "ConflictException" or attempt == 5:
                raise
            say("  another ingestion job is running; waiting")
            ctx.sleep(ctx.poll_s * 2)
    job_id = job["ingestionJob"]["ingestionJobId"]
    waited = 0.0
    while True:
        current = agent.get_ingestion_job(knowledgeBaseId=kb_id, dataSourceId=ds_id, ingestionJobId=job_id)
        info = dict(current["ingestionJob"])
        status = info["status"]
        if status in ("COMPLETE", "FAILED", "STOPPED"):
            break
        if waited >= timeout_s:
            raise StepFailedError(f"ingestion {job_id} still {status} after {timeout_s:.0f}s")
        say(f"  ingestion {status}…")
        ctx.sleep(ctx.poll_s)
        waited += ctx.poll_s
    stats = info.get("statistics", {})
    if status != "COMPLETE" or stats.get("numberOfDocumentsFailed", 0):
        reasons = "; ".join(info.get("failureReasons", [])) or f"status {status}, stats {stats}"
        raise StepFailedError(f"ingestion failed: {reasons}", "check the .metadata.json sidecars and the KB role")
    return info


def calibrate(ctx: Ctx, kb_id: str) -> tuple[float, dict[str, tuple[str | None, float]]]:
    runtime = ctx.client("bedrock-agent-runtime")
    results: dict[str, tuple[str | None, float]] = {}
    for expected, query in CALIBRATION_QUERIES.items():
        response = runtime.retrieve(
            knowledgeBaseId=kb_id,
            retrievalQuery={"text": query},
            retrievalConfiguration={"vectorSearchConfiguration": {"numberOfResults": 3}},
        )
        hits = response.get("retrievalResults", [])
        acceptable = ACCEPTABLE_DOCS.get(expected, {expected})
        # Calibrate on the best *acceptable* hit, not whatever ranked first: the floor must
        # let the right runbook (or its post-mortem) through even when it ranks second.
        match = next((h for h in hits if (h.get("metadata") or {}).get("doc_id") in acceptable), None)
        chosen = match or (hits[0] if hits else {})
        doc = (chosen.get("metadata") or {}).get("doc_id")
        results[expected] = (str(doc) if doc else None, float(chosen.get("score", 0.0)))
    # round() first: (0.70 - 0.05) * 100 is 64.999… in binary floating point.
    lowest = min(score for _, score in results.values())
    floor = max(FLOOR_MIN, math.floor(round((lowest - 0.05) * 100, 6)) / 100)
    return floor, results


def seed(ctx: Ctx) -> None:
    outputs = load_outputs()
    say("▶ uploading runbooks")
    count = upload_runbooks(ctx, outputs["RunbooksBucketName"])
    say(f"  ✓ {count} files → s3://{outputs['RunbooksBucketName']}/runbooks/")
    say("▶ knowledge base ingestion")
    try:
        info = run_ingestion(ctx, outputs["KnowledgeBaseId"], outputs["DataSourceId"])
    except Exception as err:
        # Usually the Titan embeddings quota or a new-account hold ("Operation not allowed").
        # Diagnoses still work, without citations; re-run `scripts/btm_aws.py seed` once granted.
        reason = err.message if isinstance(err, StepFailedError) else f"{type(err).__name__}: {str(err)[:160]}"
        say(f"  ⚠ ingestion failed ({reason}); continuing without KB citations (re-run `seed` later)")
        ctx.state["kb_degraded"] = True
        ctx.persist()
        return
    ctx.state["kb_degraded"] = False
    stats = info.get("statistics", {})
    say(
        f"  ✓ indexed {stats.get('numberOfNewDocumentsIndexed', 0)} new / "
        f"{stats.get('numberOfModifiedDocumentsIndexed', 0)} modified, 0 failed"
    )
    say("▶ retrieval calibration")
    floor, results = calibrate(ctx, outputs["KnowledgeBaseId"])
    misses = []
    for expected, (doc, score) in results.items():
        ok = doc in ACCEPTABLE_DOCS.get(expected, {expected})
        if not ok:
            misses.append(expected)
        say(f"  {'✓' if ok else '⚠'} {expected} query: matched {doc} score {score:.3f}")
    current = float(ctx.state.get("kb_min_score", cdk_context().get("btmKbMinScore", 0.40)))
    ctx.state.update(calibration={k: list(v) for k, v in results.items()}, recommended_kb_min_score=floor)
    if floor < current:
        say(f"  relevance floor {current:.2f} would drop a correct runbook; lowering to {floor:.2f}")
        ctx.state["kb_min_score"] = floor
        ctx.state["redeploy_needed"] = True
    ctx.persist()
    if misses:
        say(f"  ⚠ no matching document in the top 3 for {', '.join(misses)}: diagnosis still works, citations weaker")


# ---------------------------------------------------------------- configure


def configure(ctx: Ctx) -> None:
    from btm_cli import config as cfg

    outputs = load_outputs()
    secret = ctx.client("secretsmanager").get_secret_value(SecretId=outputs["ApiTokenSecretArn"])["SecretString"]
    path = cfg.save(outputs["ApiUrl"], secret, "http://localhost:8000")
    say(f"▶ btm configured: {path} (token {cfg.mask(secret)})")


# ---------------------------------------------------------------- smoke


def _wait_status(client: Any, crash_id: str, targets: set[str], timeout_s: float, ctx: Ctx) -> dict[str, Any]:
    waited = 0.0
    crash: dict[str, Any] = {}
    while waited <= timeout_s:
        crash = dict(client.get_crash(crash_id))
        if crash.get("status") in targets:
            return crash
        ctx.sleep(3)
        waited += 3
    raise StepFailedError(
        f"{crash_id} stuck at {crash.get('status')} (wanted {'/'.join(sorted(targets))})",
        "open the Step Functions execution in the console and read the failed state's error",
    )


def smoke(ctx: Ctx, api_client: Any | None = None) -> dict[str, Any]:
    from btm_cli import config as cfg
    from btm_cli.client import ApiError, BtmClient

    outputs = load_outputs()
    conf = cfg.load()
    client = api_client or BtmClient(conf.api_url, conf.api_token)
    say("▶ smoke 1/2: PII canary must be blocked and deleted")
    canary = client.trigger("pii-canary")["crash_id"]
    _wait_status(client, canary, {"PII_BLOCKED"}, 90, ctx)
    try:
        client.get_payload(canary)
        raise StepFailedError(
            "canary payload is still served", "Layer 2 did not fail closed; check btm-verify-pii logs"
        )
    except ApiError as err:
        if err.status != 410:
            raise StepFailedError(f"canary payload returned {err.status}, expected 410") from err
    try:
        ctx.client("s3").head_object(Bucket=outputs["ReplaysBucketName"], Key=f"crashes/{canary}.json")
        raise StepFailedError("canary snapshot still in S3", "DeleteBlockedSnapshot did not run")
    except StepFailedError:
        raise
    except Exception as err:
        if _error_code(err) not in ("404", "NoSuchKey", "NotFound"):
            raise
    say(f"  ✓ {canary} PII_BLOCKED, payload 410, object deleted")

    say("▶ smoke 2/2: checkout bug must be diagnosed and parked for a fix")
    crash_id = client.trigger("checkout-gst-decimal")["crash_id"]
    crash = _wait_status(client, crash_id, {"AWAITING_FIX"}, 240, ctx)
    diagnosis = crash.get("diagnosis") or {}
    source = diagnosis.get("diagnosis_source")
    citations = len(diagnosis.get("citations") or [])
    say(f"  ✓ {crash_id} AWAITING_FIX · {source} · confidence {diagnosis.get('confidence')} · {citations} citations")
    if source != "AGENT":
        say(f"  ⚠ fallback diagnosis (agent_error={diagnosis.get('agent_error')}); see ROLLOUT_GUIDE §3 model rows")
    result = {"canary": canary, "crash_id": crash_id, "diagnosis_source": source, "citations": citations}
    ctx.state["last_smoke"] = result
    ctx.persist()
    return result


# ---------------------------------------------------------------- status / teardown


def status(ctx: Ctx) -> None:
    outputs = load_outputs()
    for key in (
        "ApiUrl",
        "KnowledgeBaseId",
        "DataSourceId",
        "StateMachineArn",
        "ReplaysBucketName",
        "RunbooksBucketName",
        "DashboardUrl",
    ):
        say(f"  {key:20} {outputs.get(key)}")
    for key in ("model_id", "model_base_id", "kb_min_score", "recommended_kb_min_score", "last_smoke"):
        if key in ctx.state:
            say(f"  {key:20} {ctx.state[key]}")


def scan_crashes(ctx: Ctx, table_name: str) -> list[dict[str, Any]]:
    from boto3.dynamodb.types import TypeDeserializer

    from shared.ddb import from_ddb

    deserializer = TypeDeserializer()
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {"TableName": table_name}
    while True:
        page = ctx.client("dynamodb").scan(**kwargs)
        for raw in page.get("Items", []):
            items.append(from_ddb({k: deserializer.deserialize(v) for k, v in raw.items()}))
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def report(ctx: Ctx) -> str:
    """Measured numbers for the writeup, from the live crash table (read-only)."""
    from event_report import render, summarize

    outputs = load_outputs()
    text: str = render(summarize(scan_crashes(ctx, outputs["TableName"])))
    path = STATE_FILE.parent / "event-report.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    say(text)
    say(f"  saved to {path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}")
    return text


def _delete_prefix(ctx: Ctx, bucket: str, prefix: str) -> int:
    s3 = ctx.client("s3")
    deleted, kwargs = 0, {"Bucket": bucket, "Prefix": prefix}
    while True:
        page = s3.list_objects_v2(**kwargs)
        keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
        if keys:
            s3.delete_objects(Bucket=bucket, Delete={"Objects": keys, "Quiet": True})
            deleted += len(keys)
        if not page.get("IsTruncated"):
            return deleted
        kwargs["ContinuationToken"] = page["NextContinuationToken"]


def reset(ctx: Ctx, confirmed: bool) -> dict[str, int]:
    """Empty the crash history before a recording, keeping the stack, runbooks and seeded post-mortems."""
    if not confirmed:
        raise StepFailedError(
            "reset deletes every crash, its snapshot and every generated post-mortem", "re-run with --yes"
        )
    outputs = load_outputs()
    say("▶ reset: crash history only (stack, runbooks and PM-2025-* post-mortems stay)")
    sfn = ctx.client("stepfunctions")
    stopped, kwargs = 0, {"stateMachineArn": outputs["StateMachineArn"], "statusFilter": "RUNNING"}
    while True:
        page = sfn.list_executions(**kwargs)
        for execution in page.get("executions", []):
            sfn.stop_execution(executionArn=execution["executionArn"], cause="btm reset before a demo")
            stopped += 1
        if not page.get("nextToken"):
            break
        kwargs["nextToken"] = page["nextToken"]

    ddb = ctx.client("dynamodb")
    keys: list[dict[str, Any]] = []
    scan_kwargs: dict[str, Any] = {"TableName": outputs["TableName"], "ProjectionExpression": "pk, sk"}
    while True:
        page = ddb.scan(**scan_kwargs)
        keys.extend(page.get("Items", []))
        if "LastEvaluatedKey" not in page:
            break
        scan_kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    for start in range(0, len(keys), 25):
        requests = {outputs["TableName"]: [{"DeleteRequest": {"Key": k}} for k in keys[start : start + 25]]}
        for attempt in range(8):
            requests = ddb.batch_write_item(RequestItems=requests).get("UnprocessedItems") or {}
            if not requests:
                break
            ctx.sleep(min(0.2 * 2**attempt, 5.0))  # DynamoDB returns unprocessed items when it throttles
        else:
            raise StepFailedError("DynamoDB kept throttling the deletes", "re-run reset; it is safe to repeat")

    snapshots = _delete_prefix(ctx, outputs["ReplaysBucketName"], "crashes/")
    # Generated post-mortems are postmortems/crs_*.md; the seeded PM-2025-* documents live under runbooks/.
    postmortems = _delete_prefix(ctx, outputs["RunbooksBucketName"], "postmortems/crs_")
    if postmortems:
        try:
            ctx.client("bedrock-agent").start_ingestion_job(
                knowledgeBaseId=outputs["KnowledgeBaseId"], dataSourceId=outputs["DataSourceId"]
            )
        except Exception as err:  # the KB re-syncs on the next seed or resolve anyway
            say(f"  ⚠ KB re-sync not started ({type(err).__name__}); it catches up on the next ingestion")
    result = {"executions_stopped": stopped, "crashes": len(keys), "snapshots": snapshots, "postmortems": postmortems}
    say("  ✓ " + ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in result.items()))
    return result


def teardown(ctx: Ctx, confirmed: bool) -> None:
    if not confirmed:
        raise StepFailedError("teardown deletes every BTM resource", "re-run with --yes")
    if "account" not in ctx.state:
        ctx.state["account"] = str(ctx.client("sts").get_caller_identity()["Account"])
    command = ["cdk", "destroy", STACK, "--force", "--app", f"{sys.executable} infra/app.py"]
    if ctx.run(command, cdk_env(ctx)) != 0:
        raise StepFailedError("cdk destroy failed", "re-run teardown; vector index deletion can lag the KB")
    clear_pending_secret(ctx)
    say("  ✓ stack destroyed")


def run_all(ctx: Ctx) -> None:
    preflight(ctx)
    deploy(ctx)
    seed(ctx)
    if ctx.state.pop("redeploy_needed", False):
        say("▶ redeploying with the calibrated relevance floor")
        if ctx.run(deploy_command(ctx), cdk_env(ctx)) != 0:
            raise StepFailedError("redeploy with the new floor failed")
        ctx.persist()
    configure(ctx)
    smoke(ctx)
    outputs = load_outputs()
    say(f"\n✓ BTM is live in {REGION} ({outputs['ApiUrl']}). Next:")
    say("  btm up          # demo service on :8000, wired to the live API")
    say("  btm doctor      # everything green?")
    say("  btm dashboard   # opens the dashboard already connected")
    if ctx.state.get("agent_degraded") or ctx.state.get("kb_degraded"):
        say(
            "\n⚠ DEGRADED: the demo works end to end, but diagnoses are rule-based"
            + (" and cite no runbooks" if ctx.state.get("kb_degraded") else "")
            + "."
        )
        say("  Once Bedrock access/quotas are granted: `python scripts/btm_aws.py preflight` then `seed`, and redeploy")
        say("  with `python scripts/btm_aws.py deploy` if preflight picked a different model.")
    if outputs.get("DashboardUrl"):
        say(f"  CloudWatch: {outputs['DashboardUrl']}")


DEMO_SITE = "BtmDemoSite"
DEMO_OUTPUTS = ROOT / ".btm" / "demo-site-outputs.json"


def demo_site(ctx: Ctx) -> str:
    """Publish the dashboard's recorded demo on CloudFront (no API, no token): a link anyone can open."""
    say("▶ demo site: dashboard/ on S3 + CloudFront (recorded data only)")
    DEMO_OUTPUTS.parent.mkdir(parents=True, exist_ok=True)
    command = [
        "cdk",
        "deploy",
        DEMO_SITE,
        "--app",
        f"{sys.executable} infra/app.py",
        "--require-approval",
        "never",
        "--outputs-file",
        str(DEMO_OUTPUTS),
    ]
    if ctx.run(command, cdk_env(ctx)) != 0:
        raise StepFailedError("demo site deploy failed", "check the CloudFront error above; re-run demo-site")
    url = str(json.loads(DEMO_OUTPUTS.read_text())[DEMO_SITE]["DemoUrl"])
    say(f"  ✓ {url}  (opens the recorded demo; CloudFront can take a few minutes to serve it everywhere)")
    return url


def upgrade(ctx: Ctx, every_minutes: float) -> None:
    """Unattended: wait for Bedrock access, then re-run the full idempotent rollout and report the result."""
    if wait_for_access(ctx, every_minutes):
        raise StepFailedError("Bedrock access is still pending", "re-run `make aws-upgrade` later")
    for key in ("agent_degraded", "kb_degraded"):
        ctx.state.pop(key, None)
    run_all(ctx)
    source = (ctx.state.get("last_smoke") or {}).get("diagnosis_source")
    if source != "AGENT":
        raise StepFailedError(
            f"quotas look granted but the smoke diagnosis is still {source}",
            "the account may still be under verification; `python scripts/btm_aws.py preflight` shows the model error",
        )
    say("✓ upgraded: diagnoses now come from the Bedrock agent")
    report(ctx)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "step",
        choices=[
            "all",
            "access",
            "wait",
            "upgrade",
            "demo-site",
            "preflight",
            "deploy",
            "seed",
            "configure",
            "smoke",
            "status",
            "report",
            "reset",
            "teardown",
        ],
    )
    parser.add_argument("--profile", default=default_profile())
    parser.add_argument("--yes", action="store_true", help="confirm reset or teardown")
    parser.add_argument("--every", type=float, default=30.0, help="minutes between checks for `wait` and `upgrade`")
    args = parser.parse_args(argv)
    os.environ.setdefault("AWS_REGION", REGION)
    os.environ.setdefault("AWS_DEFAULT_REGION", REGION)
    ctx = Ctx(client=boto_factory(args.profile), credentials=lambda: session_env(args.profile))
    steps: dict[str, Callable[[], Any]] = {
        "all": lambda: run_all(ctx),
        "access": lambda: access(ctx),
        "wait": lambda: wait_for_access(ctx, args.every),
        "upgrade": lambda: upgrade(ctx, args.every),
        "demo-site": lambda: demo_site(ctx),
        "preflight": lambda: preflight(ctx),
        "deploy": lambda: deploy(ctx),
        "seed": lambda: seed(ctx),
        "configure": lambda: configure(ctx),
        "smoke": lambda: smoke(ctx),
        "status": lambda: status(ctx),
        "report": lambda: report(ctx),
        "reset": lambda: reset(ctx, args.yes),
        "teardown": lambda: teardown(ctx, args.yes),
    }
    try:
        steps[args.step]()
    except StepFailedError as err:
        say(f"\n✗ {args.step} failed: {err.message}")
        if err.hint:
            say(f"  fix: {err.hint}")
        return 1
    except Exception as err:
        say(f"\n✗ {args.step} failed: {type(err).__name__}: {err}")
        hint = hint_for(str(err))
        if hint:
            say(f"  fix: {hint}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
