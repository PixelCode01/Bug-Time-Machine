from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

import btm_aws


def client_error(code: str, message: str = "x") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "Op")


@dataclass
class Fake:
    """A tiny programmable stand-in for any boto3 client."""

    handlers: dict[str, Any] = field(default_factory=dict)
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or name in ("handlers", "calls"):
            raise AttributeError(name)

        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((name, kwargs))
            handler = self.handlers[name]
            result = handler(*args, **kwargs) if callable(handler) else handler
            if isinstance(result, Exception):
                raise result
            return result

        return call


def upload_file(path: str, bucket: str, key: str, ExtraArgs: dict[str, str]) -> None:
    return None


@dataclass
class Env:
    clients: dict[str, Fake]
    commands: list[list[str]] = field(default_factory=list)
    exit_codes: list[int] = field(default_factory=list)

    def ctx(self) -> btm_aws.Ctx:
        def run(command: Sequence[str], env: dict[str, str]) -> int:
            self.commands.append(list(command))
            return self.exit_codes.pop(0) if self.exit_codes else 0

        return btm_aws.Ctx(client=lambda name: self.clients[name], run=run, sleep=lambda _: None, state={}, poll_s=1)


def converse_reply(text: str) -> dict[str, Any]:
    return {"output": {"message": {"content": [{"text": text}]}}}


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(btm_aws, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(btm_aws, "OUTPUTS_FILE", tmp_path / "cdk-outputs.json")
    monkeypatch.setenv("BTM_CONFIG_PATH", str(tmp_path / "config.toml"))
    return tmp_path


def healthy_clients(profile_models: list[str] | None = None) -> dict[str, Fake]:
    ids = profile_models or ["global.anthropic.claude-sonnet-4-6", "apac.amazon.nova-pro-v1:0"]
    return {
        "sts": Fake({"get_caller_identity": {"Account": "123456789012"}}),
        "bedrock": Fake(
            {
                "list_foundation_models": {
                    "modelSummaries": [{"modelId": btm_aws.TITAN, "modelLifecycle": {"status": "ACTIVE"}}]
                },
                "list_inference_profiles": {"inferenceProfileSummaries": [{"inferenceProfileId": i} for i in ids]},
                "get_inference_profile": lambda inferenceProfileIdentifier: {
                    "models": [
                        {"modelArn": f"arn:aws:bedrock:{r}::foundation-model/anthropic.claude-sonnet-4-6"}
                        for r in ("ap-southeast-2", "us-east-1")
                    ]
                },
            }
        ),
        "bedrock-runtime": Fake({"converse": converse_reply("OK")}),
        "s3vectors": Fake({"list_vector_buckets": {"vectorBuckets": []}}),
        "cloudformation": Fake({"describe_stacks": {"Stacks": [{"StackStatus": "CREATE_COMPLETE"}]}}),
        "secretsmanager": Fake({"describe_secret": client_error("ResourceNotFoundException")}),
    }


def test_preflight_selects_configured_model(isolated: Path) -> None:
    env = Env(healthy_clients())
    state = btm_aws.preflight(env.ctx())
    assert state["account"] == "123456789012"
    assert state["model_id"] == "global.anthropic.claude-sonnet-4-6"
    assert state["model_base_id"] == "anthropic.claude-sonnet-4-6"
    assert state["bootstrapped"] is True
    assert json.loads((isolated / "state.json").read_text())["model_id"] == state["model_id"]


def test_preflight_falls_back_to_next_model(isolated: Path) -> None:
    clients = healthy_clients()

    def converse(modelId: str, **_: Any) -> Any:
        if modelId.startswith("global."):
            return client_error("AccessDeniedException", "Model use case details have not been submitted")
        return converse_reply("OK")

    clients["bedrock-runtime"].handlers["converse"] = converse
    state = btm_aws.preflight(Env(clients).ctx())
    assert state["model_id"] == "apac.amazon.nova-pro-v1:0"


def test_preflight_without_model_access_deploys_degraded(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    clients = healthy_clients()
    clients["bedrock-runtime"].handlers["converse"] = client_error(
        "AccessDeniedException", "Model use case details have not been submitted"
    )
    ctx = Env(clients).ctx()
    btm_aws.preflight(ctx)
    out = capsys.readouterr().out
    assert ctx.state["agent_degraded"] is True
    assert ctx.state["model_id"] == "global.anthropic.claude-sonnet-4-6"
    assert "DEGRADED" in out
    assert "Model access" in out


def test_preflight_missing_bootstrap_and_s3vectors(isolated: Path) -> None:
    clients = healthy_clients()
    clients["cloudformation"].handlers["describe_stacks"] = client_error(
        "ValidationError", "Stack with id CDKToolkit does not exist"
    )
    assert btm_aws.preflight(Env(clients).ctx())["bootstrapped"] is False
    clients["s3vectors"].handlers["list_vector_buckets"] = client_error("UnknownEndpoint", "Could not connect")
    with pytest.raises(btm_aws.StepFailedError, match="S3 Vectors"):
        btm_aws.preflight(Env(clients).ctx())


def test_preflight_bad_credentials(isolated: Path) -> None:
    clients = healthy_clients()
    clients["sts"].handlers["get_caller_identity"] = client_error("ExpiredToken", "ExpiredToken: token expired")
    with pytest.raises(btm_aws.StepFailedError) as caught:
        btm_aws.preflight(Env(clients).ctx())
    assert "aws login" in caught.value.hint


def test_deploy_bootstraps_then_deploys_with_context(isolated: Path) -> None:
    env = Env(healthy_clients())
    ctx = env.ctx()
    ctx.state.update(
        account="123456789012", model_id="apac.x", model_base_id="base.x", bootstrapped=False, kb_min_score=0.35
    )
    btm_aws.deploy(ctx)
    assert env.commands[0][-1] == "scripts/build_lambdas.py"
    assert env.commands[1][:3] == ["cdk", "bootstrap", "aws://123456789012/ap-southeast-2"]
    deploy = env.commands[2]
    assert deploy[:3] == ["cdk", "deploy", "BtmStack"]
    assert "btmModelId=apac.x" in deploy
    assert "btmModelBaseId=base.x" in deploy
    assert "btmKbMinScore=0.35" in deploy
    assert ctx.state["bootstrapped"] is True


def test_deploy_retries_once_then_fails(isolated: Path) -> None:
    env = Env(healthy_clients(), exit_codes=[0, 1, 1])
    ctx = env.ctx()
    ctx.state.update(account="1", model_id="m", model_base_id="b", bootstrapped=True)
    with pytest.raises(btm_aws.StepFailedError, match="twice"):
        btm_aws.deploy(ctx)
    assert [c[1] for c in env.commands] == ["scripts/build_lambdas.py", "deploy", "deploy"]


def write_outputs(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "BtmStack": {
                    "ApiUrl": "https://abc.execute-api.ap-southeast-2.amazonaws.com",
                    "RunbooksBucketName": "runbooks-bucket",
                    "ReplaysBucketName": "replays-bucket",
                    "KnowledgeBaseId": "KB1",
                    "DataSourceId": "DS1",
                    "ApiTokenSecretArn": "arn:aws:secretsmanager:ap-southeast-2:1:secret:btm/api-token",
                }
            }
        )
    )


def seed_clients(scores: dict[str, float], ingestion: list[dict[str, Any]]) -> dict[str, Fake]:
    statuses = list(ingestion)

    def retrieve(knowledgeBaseId: str, retrievalQuery: dict[str, str], **_: Any) -> Any:
        doc = next(d for d, q in btm_aws.CALIBRATION_QUERIES.items() if q == retrievalQuery["text"])
        return {"retrievalResults": [{"metadata": {"doc_id": doc}, "score": scores[doc]}]}

    return {
        "s3": Fake({"upload_file": upload_file}),
        "bedrock-agent": Fake(
            {
                "start_ingestion_job": {"ingestionJob": {"ingestionJobId": "J1"}},
                "get_ingestion_job": lambda **_: {"ingestionJob": statuses.pop(0)},
            }
        ),
        "bedrock-agent-runtime": Fake({"retrieve": retrieve}),
    }


def test_seed_uploads_ingests_and_lowers_floor(isolated: Path) -> None:
    write_outputs(isolated / "cdk-outputs.json")
    complete = {"status": "COMPLETE", "statistics": {"numberOfNewDocumentsIndexed": 6, "numberOfDocumentsFailed": 0}}
    clients = seed_clients({"RB-001": 0.62, "RB-002": 0.41, "RB-003": 0.55}, [{"status": "IN_PROGRESS"}, complete])
    env = Env(clients)
    ctx = env.ctx()
    btm_aws.seed(ctx)
    uploads = [c for c in clients["s3"].calls if c[0] == "upload_file"]
    assert len(uploads) == 12
    assert ctx.state["kb_min_score"] == 0.36
    assert ctx.state["redeploy_needed"] is True


def test_seed_keeps_floor_when_scores_are_high(isolated: Path) -> None:
    write_outputs(isolated / "cdk-outputs.json")
    complete = {"status": "COMPLETE", "statistics": {"numberOfDocumentsFailed": 0}}
    env = Env(seed_clients({"RB-001": 0.8, "RB-002": 0.7, "RB-003": 0.75}, [complete]))
    ctx = env.ctx()
    btm_aws.seed(ctx)
    assert "kb_min_score" not in ctx.state
    assert ctx.state["recommended_kb_min_score"] == 0.65


def test_seed_continues_without_citations_when_ingestion_fails(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_outputs(isolated / "cdk-outputs.json")
    failed = {"status": "FAILED", "failureReasons": ["Too many requests: embeddings quota"], "statistics": {}}
    ctx = Env(seed_clients({}, [failed])).ctx()
    btm_aws.seed(ctx)
    assert ctx.state["kb_degraded"] is True
    assert "Too many requests" in capsys.readouterr().out


def test_ingestion_waits_out_conflict(isolated: Path) -> None:
    write_outputs(isolated / "cdk-outputs.json")
    attempts = [client_error("ConflictException"), {"ingestionJob": {"ingestionJobId": "J2"}}]
    complete = {"status": "COMPLETE", "statistics": {"numberOfDocumentsFailed": 0}}
    clients = seed_clients({"RB-001": 0.7, "RB-002": 0.7, "RB-003": 0.7}, [complete])
    clients["bedrock-agent"].handlers["start_ingestion_job"] = lambda **_: attempts.pop(0)
    btm_aws.seed(Env(clients).ctx())
    assert attempts == []


def test_configure_writes_cli_config(isolated: Path) -> None:
    write_outputs(isolated / "cdk-outputs.json")
    env = Env({"secretsmanager": Fake({"get_secret_value": {"SecretString": "secret-token-123"}})})
    btm_aws.configure(env.ctx())
    text = (isolated / "config.toml").read_text()
    assert 'api_url = "https://abc.execute-api.ap-southeast-2.amazonaws.com"' in text
    assert 'api_token = "secret-token-123"' in text


@dataclass
class FakeApi:
    statuses: dict[str, list[str]]
    payload_status: int = 410
    triggered: list[str] = field(default_factory=list)

    def trigger(self, scenario: str) -> dict[str, str]:
        self.triggered.append(scenario)
        return {"crash_id": f"crs_{scenario}"}

    def get_crash(self, crash_id: str) -> dict[str, Any]:
        queue = self.statuses[crash_id]
        status = queue.pop(0) if len(queue) > 1 else queue[0]
        diagnosis = {"diagnosis_source": "AGENT", "confidence": 0.86, "citations": [{}]}
        return {"crash_id": crash_id, "status": status, "diagnosis": diagnosis}

    def get_payload(self, crash_id: str) -> dict[str, Any]:
        from btm_cli.client import ApiError

        raise ApiError(self.payload_status, "PAYLOAD_DELETED", "gone")


def test_smoke_passes(isolated: Path) -> None:
    write_outputs(isolated / "cdk-outputs.json")
    (isolated / "config.toml").write_text('[default]\napi_url = "https://x"\napi_token = "t"\n')
    api = FakeApi(
        {
            "crs_pii-canary": ["CAPTURED", "PII_BLOCKED"],
            "crs_checkout-gst-decimal": ["CAPTURED", "DIAGNOSED", "AWAITING_FIX"],
        }
    )
    env = Env({"s3": Fake({"head_object": client_error("404")})})
    result = btm_aws.smoke(env.ctx(), api_client=api)
    assert result == {
        "canary": "crs_pii-canary",
        "crash_id": "crs_checkout-gst-decimal",
        "diagnosis_source": "AGENT",
        "citations": 1,
    }


def test_smoke_detects_leaky_canary(isolated: Path) -> None:
    write_outputs(isolated / "cdk-outputs.json")
    (isolated / "config.toml").write_text('[default]\napi_url = "https://x"\napi_token = "t"\n')
    api = FakeApi({"crs_pii-canary": ["PII_BLOCKED"]})
    env = Env({"s3": Fake({"head_object": {"ContentLength": 10}})})
    with pytest.raises(btm_aws.StepFailedError, match="still in S3"):
        btm_aws.smoke(env.ctx(), api_client=api)


def test_smoke_timeout_names_the_stuck_status(isolated: Path) -> None:
    write_outputs(isolated / "cdk-outputs.json")
    (isolated / "config.toml").write_text('[default]\napi_url = "https://x"\napi_token = "t"\n')
    api = FakeApi({"crs_pii-canary": ["CAPTURED"]})
    with pytest.raises(btm_aws.StepFailedError, match="stuck at CAPTURED"):
        btm_aws.smoke(Env({}).ctx(), api_client=api)


def test_teardown_requires_confirmation(isolated: Path) -> None:
    env = Env(healthy_clients())
    with pytest.raises(btm_aws.StepFailedError) as caught:
        btm_aws.teardown(env.ctx(), confirmed=False)
    assert "--yes" in caught.value.hint
    btm_aws.teardown(env.ctx(), confirmed=True)
    assert env.commands[-1][:4] == ["cdk", "destroy", "BtmStack", "--force"]


def test_hints_cover_common_failures() -> None:
    assert "aws login" in btm_aws.hint_for("An error occurred (ExpiredToken)")
    assert "IAM propagation" in btm_aws.hint_for("Bedrock unable to assume role arn:...")
    assert btm_aws.hint_for("something else entirely") == ""


def test_cli_entry_reports_failures(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert btm_aws.main(["teardown"]) == 1
    assert "re-run with --yes" in capsys.readouterr().out


def test_pending_secret_is_purged(isolated: Path) -> None:
    clients = healthy_clients()
    clients["secretsmanager"] = Fake(
        {"describe_secret": {"Name": "btm/api-token", "DeletedDate": "2026-12-18"}, "delete_secret": {}}
    )
    btm_aws.preflight(Env(clients).ctx())
    assert ("delete_secret", {"SecretId": "btm/api-token", "ForceDeleteWithoutRecovery": True}) in clients[
        "secretsmanager"
    ].calls


def test_live_secret_is_left_alone(isolated: Path) -> None:
    clients = healthy_clients()
    clients["secretsmanager"] = Fake({"describe_secret": {"Name": "btm/api-token"}})
    btm_aws.preflight(Env(clients).ctx())
    assert [c[0] for c in clients["secretsmanager"].calls] == ["describe_secret"]


def test_alarm_email_is_opt_in(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = Env(healthy_clients()).ctx()
    ctx.state.update(model_id="m", model_base_id="b")
    monkeypatch.delenv("BTM_ALARM_EMAIL", raising=False)
    assert not any(part.startswith("btmAlarmEmail=") for part in btm_aws.deploy_command(ctx))
    monkeypatch.setenv("BTM_ALARM_EMAIL", " oncall@example.com ")
    assert "btmAlarmEmail=oncall@example.com" in btm_aws.deploy_command(ctx)


def _crash(n: int, status: str, **extra: Any) -> dict[str, Any]:
    return {
        "pk": f"CRASH#crs_{n}",
        "sk": "META",
        "crash_id": f"crs_{n}",
        "status": status,
        "created_at": "2026-12-18T10:00:00.000Z",
        **extra,
    }


def _diag(source: str, latency_ms: int, **extra: Any) -> dict[str, Any]:
    return {
        "diagnosis_source": source,
        "latency_ms": latency_ms,
        "usage": {"input_tokens": 4000, "output_tokens": 600} if source == "AGENT" else None,
        "model_id": "global.anthropic.claude-sonnet-4-6" if source == "AGENT" else None,
        "citations": [{"s3_uri": "s3://kb/rb-001.md"}] if source == "AGENT" else [],
        "reused_from": None,
        **extra,
    }


EVENT_ITEMS = [
    _crash(1, "RESOLVED", diagnosis=_diag("AGENT", 8000), resolution={"accepted_at": "2026-12-18T10:04:12.000Z"}),
    _crash(2, "AWAITING_FIX", diagnosis=_diag("AGENT", 12000)),
    _crash(3, "AWAITING_FIX", diagnosis=_diag("AGENT", 40, reused_from="crs_2")),
    _crash(4, "DIAGNOSED", diagnosis=_diag("FALLBACK_RULES", 5)),
    _crash(5, "PII_BLOCKED"),
    {"pk": "CRASH#crs_1", "sk": "OTHER", "crash_id": "crs_1"},
]


def test_event_report_measures_only_what_happened() -> None:
    import event_report

    summary = event_report.summarize(EVENT_ITEMS)
    assert summary["crashes"] == 5
    assert summary["pii_blocked"] == 1
    assert (summary["agent"], summary["fallback"], summary["reused"]) == (3, 1, 1)
    assert summary["model_calls"] == 2
    assert summary["input_tokens"] == 8000
    assert summary["ttr_median_s"] == 252
    text = event_report.render(summary)
    assert "| Diagnoses by the Bedrock agent | 3 of 4 (75%) |" in text
    assert "| Crash → verified fix (median / fastest) | 4 min 12 s / 4 min 12 s |" in text
    assert "| Tokens per model call (mean) | 4,000 in / 600 out |" in text
    empty = event_report.render(event_report.summarize([]))
    assert "n/a" in empty


def test_report_step_scans_every_page(isolated: Path) -> None:
    from boto3.dynamodb.types import TypeSerializer

    serializer = TypeSerializer()

    def ddb(item: dict[str, Any]) -> dict[str, Any]:
        return {k: serializer.serialize(btm_aws_to_ddb(v)) for k, v in item.items()}

    pages = [
        {"Items": [ddb(i) for i in EVENT_ITEMS[:3]], "LastEvaluatedKey": {"pk": {"S": "x"}}},
        {"Items": [ddb(i) for i in EVENT_ITEMS[3:]]},
    ]
    scans: list[dict[str, Any]] = []

    def scan(**kwargs: Any) -> dict[str, Any]:
        scans.append(kwargs)
        return pages[len(scans) - 1]

    (isolated / "cdk-outputs.json").write_text(json.dumps({"BtmStack": {"TableName": "BtmCrashes"}}))
    env = Env({"dynamodb": Fake({"scan": scan})})
    text = btm_aws.report(env.ctx())
    assert len(scans) == 2
    assert scans[1]["ExclusiveStartKey"] == {"pk": {"S": "x"}}
    assert "| Crashes captured | 5 |" in text
    assert (isolated / "event-report.md").exists()


def btm_aws_to_ddb(value: Any) -> Any:
    from shared.ddb import to_ddb

    return to_ddb(value)


@pytest.mark.parametrize(
    ("limit", "marker"), [(10, "⚠ Lambda concurrency limit is 10"), (1000, "✓ Lambda concurrency limit 1000")]
)
def test_preflight_reports_lambda_concurrency(
    isolated: Path, capsys: pytest.CaptureFixture[str], limit: int, marker: str
) -> None:
    clients = healthy_clients()
    clients["lambda"] = Fake({"get_account_settings": {"AccountLimit": {"ConcurrentExecutions": limit}}})
    ctx = Env(clients).ctx()
    btm_aws.preflight(ctx)
    assert marker in capsys.readouterr().out
    assert ctx.state["lambda_concurrency"] == limit


def test_concurrency_lookup_failure_never_blocks_preflight(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    clients = healthy_clients()
    clients["lambda"] = Fake({"get_account_settings": client_error("AccessDeniedException")})
    btm_aws.preflight(Env(clients).ctx())
    assert "Lambda concurrency unknown (AccessDeniedException)" in capsys.readouterr().out


def test_calibration_uses_the_right_document_even_when_it_ranks_second(isolated: Path) -> None:
    """An unrelated runbook ranking first must not set a floor that cuts off the right one."""
    hits = {
        "RB-001": [("RB-004", 0.82), ("RB-001", 0.58)],
        "RB-002": [("PM-2025-044", 0.66), ("RB-002", 0.61)],
        "RB-003": [("RB-003", 0.71)],
    }

    def retrieve(knowledgeBaseId: str, retrievalQuery: dict[str, str], **_: Any) -> Any:
        expected = next(k for k, q in btm_aws.CALIBRATION_QUERIES.items() if q == retrievalQuery["text"])
        return {"retrievalResults": [{"metadata": {"doc_id": d}, "score": s} for d, s in hits[expected]]}

    ctx = Env({"bedrock-agent-runtime": Fake({"retrieve": retrieve})}).ctx()
    floor, results = btm_aws.calibrate(ctx, "KB")
    assert results["RB-001"] == ("RB-001", 0.58)
    assert results["RB-002"] == ("PM-2025-044", 0.66)  # the matching post-mortem counts
    assert floor == 0.53  # 0.58 - 0.05: RB-001 still passes; the top-1 score (0.82) would have cut it off


def test_scp_denial_gets_the_single_region_hint() -> None:
    message = (
        "An error occurred (AccessDeniedException) when calling the ListVectorBuckets operation: User: "
        "arn:aws:sts::123456789012:assumed-role/AccountFullAccessRole/x is not authorized to perform: "
        "s3vectors:ListVectorBuckets with an explicit deny in a service control policy"
    )
    assert "single-region" in btm_aws.hint_for(message)
    assert btm_aws.hint_for("AccessDeniedException: no model access") == btm_aws.MODEL_ACCESS_HINT


def test_cdk_gets_resolved_credentials_only_in_its_environment(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    ctx = Env(healthy_clients()).ctx()
    ctx.state["account"] = "123456789012"
    ctx.credentials = lambda: {
        "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE",
        "AWS_SECRET_ACCESS_KEY": "s",
        "AWS_SESSION_TOKEN": "t",
    }
    env = btm_aws.cdk_env(ctx)
    assert env["AWS_ACCESS_KEY_ID"] == "AKIAEXAMPLE"
    assert env["CDK_DEFAULT_ACCOUNT"] == "123456789012"
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "already-set")
    assert "AWS_SESSION_TOKEN" not in btm_aws.cdk_env(ctx)  # explicit env credentials win


def test_bedrock_readiness_flags_form_and_zero_quotas(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    quotas = [
        {
            "QuotaName": "Global cross-region model inference tokens per minute for Anthropic Claude Sonnet 4.6",
            "QuotaCode": "L-7BEE40FB",
            "Value": 0.0,
            "Adjustable": True,
        },
        {
            "QuotaName": "On-demand model inference tokens per minute for Amazon Titan Text Embeddings V2",
            "QuotaCode": "L-DE641971",
            "Value": 0.0,
            "Adjustable": False,
        },
    ]
    clients = healthy_clients()
    clients["bedrock"].handlers.update(
        get_use_case_for_model_access=client_error("ResourceNotFoundException"),
        get_foundation_model={"modelDetails": {"modelName": "Claude Sonnet 4.6"}},
    )
    clients["service-quotas"] = Fake({"list_service_quotas": {"Quotas": quotas}})
    problems = btm_aws.bedrock_readiness(Env(clients).ctx(), "global.anthropic.claude-sonnet-4-6")
    assert len(problems) == 3
    assert "use-case form" in problems[0]
    assert "--quota-code L-7BEE40FB" in problems[1]
    assert "support case" in problems[2]


def test_bedrock_readiness_quiet_when_ready(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    quotas = [
        {
            "QuotaName": "Global cross-region model inference tokens per minute for Anthropic Claude Sonnet 4.6",
            "QuotaCode": "L-7BEE40FB",
            "Value": 6_000_000.0,
            "Adjustable": True,
        },
    ]
    clients = healthy_clients()
    clients["bedrock"].handlers.update(
        get_use_case_for_model_access={"formData": "x"},
        get_foundation_model={"modelDetails": {"modelName": "Claude Sonnet 4.6"}},
    )
    clients["service-quotas"] = Fake({"list_service_quotas": {"Quotas": quotas}})
    assert btm_aws.bedrock_readiness(Env(clients).ctx(), "global.anthropic.claude-sonnet-4-6") == []
    assert "6,000,000" in capsys.readouterr().out


def test_default_profile_prefers_env_then_btm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "config"
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    assert btm_aws.default_profile() is None
    config.write_text("[profile btm]\nregion = ap-southeast-2\n")
    assert btm_aws.default_profile() == "btm"
    monkeypatch.setenv("AWS_PROFILE", "other")
    assert btm_aws.default_profile() == "other"


def test_access_step_is_read_only_and_reports_pending(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    clients = healthy_clients()
    clients["bedrock"].handlers.update(
        get_use_case_for_model_access=client_error("ResourceNotFoundException"),
        get_foundation_model={"modelDetails": {"modelName": "Claude Sonnet 4.6"}},
    )
    clients["service-quotas"] = Fake({"list_service_quotas": {"Quotas": []}})
    problems = btm_aws.access(Env(clients).ctx())
    assert problems
    assert "use-case form" in problems[0]
    called = {name for fake in clients.values() for name, _ in fake.calls}
    assert not {n for n in called if n.startswith(("create", "put", "start", "request", "delete", "converse"))}


def test_verification_hold_gets_a_calm_hint() -> None:
    assert "verification" in btm_aws.hint_for("An error occurred (PendingVerification) when calling CreateStack")
    assert "verification" in btm_aws.hint_for("Your account verification is in progress")


def test_wait_rechecks_until_ready(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    results = [["quota 0"], ["quota 0"], []]
    monkeypatch.setattr(btm_aws, "access", lambda ctx: results.pop(0))
    env = Env(healthy_clients())
    ctx = env.ctx()
    slept: list[float] = []
    ctx.sleep = slept.append
    assert btm_aws.wait_for_access(ctx, every_minutes=1) == []
    assert slept == [60, 60]


def test_seed_survives_a_refused_ingestion_start(isolated: Path) -> None:
    write_outputs(isolated / "cdk-outputs.json")
    clients = seed_clients({}, [])
    clients["bedrock-agent"].handlers["start_ingestion_job"] = client_error(
        "ValidationException", "Knowledge base role is not able to call specified bedrock embedding model"
    )
    ctx = Env(clients).ctx()
    btm_aws.seed(ctx)
    assert ctx.state["kb_degraded"] is True


def test_upgrade_waits_then_rolls_out_and_reports(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(btm_aws, "wait_for_access", lambda ctx, every: calls.append("wait") or [])

    def fake_all(ctx: btm_aws.Ctx) -> None:
        calls.append("all")
        assert "agent_degraded" not in ctx.state
        ctx.state["last_smoke"] = {"diagnosis_source": "AGENT"}

    monkeypatch.setattr(btm_aws, "run_all", fake_all)
    monkeypatch.setattr(btm_aws, "report", lambda ctx: calls.append("report") or "")
    ctx = Env(healthy_clients()).ctx()
    ctx.state["agent_degraded"] = True
    btm_aws.upgrade(ctx, every_minutes=1)
    assert calls == ["wait", "all", "report"]


def test_upgrade_stops_when_access_is_still_pending(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(btm_aws, "wait_for_access", lambda ctx, every: ["quota 0"])
    monkeypatch.setattr(btm_aws, "run_all", lambda ctx: pytest.fail("must not deploy"))
    with pytest.raises(btm_aws.StepFailedError, match="still pending"):
        btm_aws.upgrade(Env(healthy_clients()).ctx(), every_minutes=1)


def test_upgrade_flags_a_smoke_that_is_still_rule_based(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(btm_aws, "wait_for_access", lambda ctx, every: [])
    monkeypatch.setattr(
        btm_aws, "run_all", lambda ctx: ctx.state.update(last_smoke={"diagnosis_source": "FALLBACK_RULES"})
    )
    with pytest.raises(btm_aws.StepFailedError, match="FALLBACK_RULES"):
        btm_aws.upgrade(Env(healthy_clients()).ctx(), every_minutes=1)


def test_reset_empties_crash_history_but_keeps_seeded_documents(isolated: Path) -> None:
    outputs = isolated / "cdk-outputs.json"
    write_outputs(outputs)
    data = json.loads(outputs.read_text())
    data["BtmStack"].update(TableName="BtmCrashes", StateMachineArn="arn:aws:states:ap-southeast-2:1:stateMachine:p")
    outputs.write_text(json.dumps(data))
    deleted: dict[str, list[str]] = {}
    listed_prefixes: list[str] = []

    def list_objects_v2(Bucket: str, Prefix: str, **_: Any) -> dict[str, Any]:
        listed_prefixes.append(Prefix)
        names = {"crashes/": ["crashes/crs_a.json", "crashes/crs_b.json"], "postmortems/crs_": ["postmortems/crs_a.md"]}
        return {"Contents": [{"Key": k} for k in names.get(Prefix, [])], "IsTruncated": False}

    def delete_objects(Bucket: str, Delete: dict[str, Any]) -> dict[str, Any]:
        deleted.setdefault(Bucket, []).extend(o["Key"] for o in Delete["Objects"])
        return {}

    items = [{"pk": {"S": f"CRASH#crs_{i}"}, "sk": {"S": "META"}} for i in range(30)]
    writes: list[int] = []
    clients = {
        "stepfunctions": Fake(
            {
                "list_executions": {"executions": [{"executionArn": "arn:exec:1"}, {"executionArn": "arn:exec:2"}]},
                "stop_execution": {},
            }
        ),
        "dynamodb": Fake(
            {
                "scan": {"Items": items},
                "batch_write_item": lambda RequestItems: writes.append(len(RequestItems["BtmCrashes"])) or {},
            }
        ),
        "s3": Fake({"list_objects_v2": list_objects_v2, "delete_objects": delete_objects}),
        "bedrock-agent": Fake({"start_ingestion_job": client_error("ValidationException", "Operation not allowed")}),
    }
    env = Env(clients)
    with pytest.raises(btm_aws.StepFailedError, match="deletes every crash"):
        btm_aws.reset(env.ctx(), confirmed=False)
    result = btm_aws.reset(env.ctx(), confirmed=True)
    assert result == {"executions_stopped": 2, "crashes": 30, "snapshots": 2, "postmortems": 1}
    assert writes == [25, 5], "DynamoDB batch writes hold at most 25 deletes"
    assert listed_prefixes == ["crashes/", "postmortems/crs_"], "runbooks/ (with PM-2025-*) is never touched"
    assert deleted == {
        "replays-bucket": ["crashes/crs_a.json", "crashes/crs_b.json"],
        "runbooks-bucket": ["postmortems/crs_a.md"],
    }


def test_reset_backs_off_while_dynamodb_returns_unprocessed_items(isolated: Path) -> None:
    outputs = isolated / "cdk-outputs.json"
    write_outputs(outputs)
    data = json.loads(outputs.read_text())
    data["BtmStack"].update(TableName="BtmCrashes", StateMachineArn="arn:aws:states:ap-southeast-2:1:stateMachine:p")
    outputs.write_text(json.dumps(data))
    item = {"pk": {"S": "CRASH#crs_1"}, "sk": {"S": "META"}}
    responses = [{"UnprocessedItems": {"BtmCrashes": [{"DeleteRequest": {"Key": item}}]}}, {}]
    clients = {
        "stepfunctions": Fake({"list_executions": {"executions": []}}),
        "dynamodb": Fake({"scan": {"Items": [item]}, "batch_write_item": lambda RequestItems: responses.pop(0)}),
        "s3": Fake({"list_objects_v2": {"Contents": [], "IsTruncated": False}}),
    }
    ctx = Env(clients).ctx()
    slept: list[float] = []
    ctx.sleep = slept.append
    assert btm_aws.reset(ctx, confirmed=True)["crashes"] == 1
    assert slept == [0.2], "one pause before retrying the unprocessed delete"


def test_wait_treats_a_missing_embeddings_quota_as_not_blocking(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent works without citations, so Claude's quota alone is enough to upgrade."""
    titan = "quota 0: On-demand model inference tokens per minute for Amazon Titan Text Embeddings V2 (L-DE641971)"
    claude = "quota 0: Global cross-region model inference tokens per minute for Anthropic Claude Sonnet 4.6"
    results = [[claude, titan], [titan]]
    monkeypatch.setattr(btm_aws, "access", lambda ctx: results.pop(0))
    ctx = Env(healthy_clients()).ctx()
    assert btm_aws.wait_for_access(ctx, every_minutes=1) == []
    assert results == []


@pytest.mark.parametrize(
    ("model", "titan", "kb", "action"),
    [
        (False, False, False, "rule-based"),
        (True, False, False, "without citations"),
        (False, True, False, "seed"),
        (True, True, False, "seed"),
        (True, True, True, "end-to-end"),
    ],
)
def test_probe_paths(model: bool, titan: bool, kb: bool, action: str) -> None:
    from io import BytesIO
    from unittest.mock import Mock

    import bedrock_probe

    runtime = Mock()
    retrieval = Mock()
    if model:
        runtime.converse.return_value = {"output": {"message": {"content": [{"text": "OK"}]}}}
    else:
        runtime.converse.side_effect = client_error("ThrottlingException")
    if titan:
        runtime.invoke_model.return_value = {"body": BytesIO(b'{"embedding":[1]}')}
    else:
        runtime.invoke_model.side_effect = client_error("ThrottlingException")
    retrieval.retrieve.return_value = {"retrievalResults": [{"metadata": {"doc_id": "RB-001" if kb else "RB-002"}}]}
    status = bedrock_probe.checks(runtime, retrieval, "model", "kb")
    assert action in bedrock_probe.recommendation(status)
