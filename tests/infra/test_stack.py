from __future__ import annotations

import json
import re
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from btm_infra.stack import BtmStack

BTM_FUNCTIONS = {"btm-ingest", "btm-verify-pii", "btm-diagnose-agent", "btm-sync-postmortem"}


@pytest.fixture(scope="module")
def template() -> Template:
    app = cdk.App(
        context={
            "btmModelId": "global.anthropic.claude-sonnet-4-6",
            "btmModelBaseId": "anthropic.claude-sonnet-4-6",
        }
    )
    stack = BtmStack(app, "BtmStack", env=cdk.Environment(account="111111111111", region="ap-southeast-2"))
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def resources(template: Template) -> dict[str, Any]:
    return dict(template.to_json()["Resources"])


def of_type(resources: dict[str, Any], kind: str) -> dict[str, Any]:
    return {k: v for k, v in resources.items() if v["Type"] == kind}


def btm_functions(resources: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in of_type(resources, "AWS::Lambda::Function").items()
        if str(v["Properties"].get("FunctionName", "")).startswith("btm-")
    }


def role_statements(resources: dict[str, Any], function_name: str) -> list[dict[str, Any]]:
    fn = next(v for v in btm_functions(resources).values() if v["Properties"]["FunctionName"] == function_name)
    role_id = fn["Properties"]["Role"]["Fn::GetAtt"][0]
    statements: list[dict[str, Any]] = []
    for policy in of_type(resources, "AWS::IAM::Policy").values():
        if {"Ref": role_id} in policy["Properties"]["Roles"]:
            statements.extend(policy["Properties"]["PolicyDocument"]["Statement"])
    return statements


def actions_of(statements: list[dict[str, Any]]) -> set[str]:
    found: set[str] = set()
    for statement in statements:
        action = statement["Action"]
        found.update([action] if isinstance(action, str) else action)
    return found


def test_vector_store_resources_t01(template: Template) -> None:
    template.resource_count_is("AWS::S3Vectors::VectorBucket", 1)
    template.resource_count_is("AWS::S3Vectors::Index", 1)
    template.resource_count_is("AWS::Bedrock::KnowledgeBase", 1)
    template.resource_count_is("AWS::Bedrock::DataSource", 1)


def test_vector_index_config_t02(template: Template) -> None:
    template.has_resource_properties(
        "AWS::S3Vectors::Index",
        {
            "DataType": "float32",
            "Dimension": 1024,
            "DistanceMetric": "cosine",
            "IndexName": "btm-runbooks-index",
            "MetadataConfiguration": {"NonFilterableMetadataKeys": ["AMAZON_BEDROCK_TEXT", "AMAZON_BEDROCK_METADATA"]},
        },
    )


def test_no_opensearch_t03(resources: dict[str, Any]) -> None:
    assert not [r for r in resources.values() if r["Type"].startswith("AWS::OpenSearch")]


def test_knowledge_base_on_s3_vectors_t04(template: Template) -> None:
    template.has_resource_properties(
        "AWS::Bedrock::KnowledgeBase",
        {
            "StorageConfiguration": {"Type": "S3_VECTORS", "S3VectorsConfiguration": {"IndexArn": Match.any_value()}},
            "KnowledgeBaseConfiguration": {
                "VectorKnowledgeBaseConfiguration": {
                    "EmbeddingModelArn": Match.string_like_regexp(r"amazon\.titan-embed-text-v2:0$"),
                    "EmbeddingModelConfiguration": {
                        "BedrockEmbeddingModelConfiguration": {"Dimensions": 1024, "EmbeddingDataType": "FLOAT32"}
                    },
                }
            },
        },
    )


def test_kb_dependency_order_t05(resources: dict[str, Any]) -> None:
    kb = next(iter(of_type(resources, "AWS::Bedrock::KnowledgeBase").values()))
    depends = kb["DependsOn"]
    assert "KbVectorIndex" in depends
    assert any(d.startswith("KbServiceRoleDefaultPolicy") for d in depends)
    data_source = next(iter(of_type(resources, "AWS::Bedrock::DataSource").values()))
    assert "BtmKnowledgeBase" in data_source["DependsOn"]
    assert "InclusionPrefixes" not in data_source["Properties"]["DataSourceConfiguration"]["S3Configuration"]


def test_four_arm64_lambdas_with_xray_t06_t07(resources: dict[str, Any]) -> None:
    functions = btm_functions(resources)
    assert {f["Properties"]["FunctionName"] for f in functions.values()} == BTM_FUNCTIONS
    for fn in functions.values():
        props = fn["Properties"]
        assert props["Runtime"] == "python3.12"
        assert props["Architectures"] == ["arm64"]
        assert props["TracingConfig"] == {"Mode": "Active"}
        assert props["Environment"]["Variables"]["POWERTOOLS_METRICS_NAMESPACE"] == "BugTimeMachine"
        assert "ReservedConcurrentExecutions" not in props


def test_teardown_safe_t08(resources: dict[str, Any]) -> None:
    buckets = of_type(resources, "AWS::S3::Bucket")
    assert len(buckets) == 2
    assert all(b["DeletionPolicy"] == "Delete" for b in buckets.values())
    assert len(of_type(resources, "Custom::S3AutoDeleteObjects")) == 2
    for kind in ("AWS::DynamoDB::Table", "AWS::S3Vectors::Index", "AWS::S3Vectors::VectorBucket"):
        assert all(r["DeletionPolicy"] == "Delete" for r in of_type(resources, kind).values())


def test_table_and_indexes_t09(template: Template) -> None:
    template.has_resource_properties(
        "AWS::DynamoDB::Table",
        {
            "TableName": "BtmCrashes",
            "KeySchema": [{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            "TimeToLiveSpecification": {"AttributeName": "expires_at", "Enabled": True},
            "GlobalSecondaryIndexes": Match.array_with(
                [
                    Match.object_like(
                        {
                            "IndexName": "StatusCreatedIndex",
                            "KeySchema": [
                                {"AttributeName": "status", "KeyType": "HASH"},
                                {"AttributeName": "created_at", "KeyType": "RANGE"},
                            ],
                        }
                    ),
                    Match.object_like({"IndexName": "FingerprintIndex"}),
                ]
            ),
        },
    )


def definition_text(resources: dict[str, Any]) -> str:
    machine = next(iter(of_type(resources, "AWS::StepFunctions::StateMachine").values()))
    return json.dumps(machine["Properties"]["DefinitionString"])


def test_state_machine_definition_t10(resources: dict[str, Any]) -> None:
    text = definition_text(resources)
    for needle in (
        "waitForTaskToken",
        "PII_BLOCKED",
        "BedrockThrottledError",
        "DeterministicFallbackDiagnosis",
        "VerifyPII",
        "PiiVerdict",
        "DiagnoseWithAgent",
        "WaitForFixVerification",
        "SyncPostMortem",
        "s3:deleteObject",
        "$$.Task.Token",
    ):
        assert needle in text, needle
    machine = next(iter(of_type(resources, "AWS::StepFunctions::StateMachine").values()))
    props = machine["Properties"]
    assert props["StateMachineName"] == "btm-crash-pipeline"
    assert props["TracingConfiguration"] == {"Enabled": True}
    assert props["LoggingConfiguration"]["IncludeExecutionData"] is False


def definition(resources: dict[str, Any]) -> dict[str, Any]:
    """Parse the ASL, replacing CloudFormation tokens (ARNs, names) with a placeholder."""
    machine = next(iter(of_type(resources, "AWS::StepFunctions::StateMachine").values()))
    parts = machine["Properties"]["DefinitionString"]["Fn::Join"][1]
    return dict(json.loads("".join(p if isinstance(p, str) else "TOKEN" for p in parts)))


def test_choice_fails_closed(resources: dict[str, Any]) -> None:
    states = definition(resources)["States"]
    choice = states["PiiVerdict"]
    assert choice["Default"] == "MarkPiiBlocked"
    rule = choice["Choices"][0]
    assert rule["Next"] == "DiagnoseWithAgent"
    assert {"Variable": "$.pii.verdict", "IsPresent": True} in rule["And"]
    assert states["VerifyPII"]["Catch"][0]["Next"] == "MarkPiiBlocked"
    # A clean block ends Succeeded, so it pages btm-pii-blocked but not btm-pipeline-failed...
    assert states["PII_BLOCKED"]["Type"] == "Succeed"
    assert states["MarkPiiBlocked"]["Catch"][0]["Next"] == "DeleteBlockedSnapshot"
    assert states["DeleteBlockedSnapshot"]["Next"] == "BlockComplete"
    assert states["DeleteBlockedSnapshot"]["Catch"][0]["Next"] == "BlockComplete"
    # ...but a failed status write or a snapshot left in S3 fails the execution.
    outcome = states["BlockComplete"]
    assert outcome["Default"] == "PII_BLOCKED"
    assert outcome["Choices"][0]["Next"] == "PII_BLOCK_INCOMPLETE"
    assert {c["Variable"] for c in outcome["Choices"][0]["Or"]} == {"$.mark_error", "$.delete_error"}
    assert states["PII_BLOCK_INCOMPLETE"]["Type"] == "Fail"


def test_wait_for_fix_and_fallback_wiring(resources: dict[str, Any]) -> None:
    states = definition(resources)["States"]
    wait = states["WaitForFixVerification"]
    assert wait["Resource"].endswith("lambda:invoke.waitForTaskToken")
    assert wait["Parameters"]["Payload"]["task_token.$"] == "$$.Task.Token"
    assert wait["TimeoutSeconds"] == 172800
    assert wait["Next"] == "SyncPostMortem"
    assert [c["Next"] for c in wait["Catch"]] == ["MarkFixTimedOut", "FIX_NOT_VERIFIED"]
    diagnose = states["DiagnoseWithAgent"]
    assert diagnose["Catch"][0]["Next"] == "DeterministicFallbackDiagnosis"
    assert any(r["ErrorEquals"] == ["BedrockThrottledError"] for r in diagnose["Retry"])
    assert "ResultSelector" not in states["VerifyPII"]


def test_single_region_arns_t11(template: Template) -> None:
    text = json.dumps(template.to_json())
    assert not re.findall(r"arn:aws:[a-z0-9-]+:(?!ap-southeast-2|\*|:)[a-z]{2}-", text)


def test_outputs_t12(template: Template) -> None:
    outputs = set(template.to_json()["Outputs"])
    assert {
        "ApiUrl",
        "ReplaysBucketName",
        "RunbooksBucketName",
        "KnowledgeBaseId",
        "DataSourceId",
        "StateMachineArn",
        "TableName",
    } <= outputs


def test_least_privilege_t13(resources: dict[str, Any]) -> None:
    for name in BTM_FUNCTIONS:
        statements = role_statements(resources, name)
        actions = actions_of(statements)
        assert "s3:DeleteObject" not in actions, name
        assert not any(a.endswith(":*") or a == "*" for a in actions), name
        for statement in statements:
            if statement["Action"] not in ("xray:PutTraceSegments", "xray:PutTelemetryRecords") and not (
                isinstance(statement["Action"], list) and statement["Action"][0].startswith("xray:")
            ):
                assert statement["Resource"] != "*", (name, statement["Action"])
    assert "s3:PutObject" not in actions_of(role_statements(resources, "btm-diagnose-agent"))
    assert "s3:GetObject" not in actions_of(role_statements(resources, "btm-sync-postmortem"))
    assert actions_of(role_statements(resources, "btm-verify-pii")) >= {"s3:GetObject", "dynamodb:UpdateItem"}
    assert "dynamodb:PutItem" not in actions_of(role_statements(resources, "btm-verify-pii"))
    assert "bedrock:Retrieve" in actions_of(role_statements(resources, "btm-diagnose-agent"))
    assert "bedrock:StartIngestionJob" in actions_of(role_statements(resources, "btm-sync-postmortem"))
    ingest = actions_of(role_statements(resources, "btm-ingest"))
    assert {"states:StartExecution", "states:SendTaskSuccess", "secretsmanager:GetSecretValue"} <= ingest
    assert not {a for a in ingest if a.startswith("bedrock:")}


def test_kb_role_trust_has_confused_deputy_guard(template: Template) -> None:
    template.has_resource_properties(
        "AWS::IAM::Role",
        {
            "AssumeRolePolicyDocument": {
                "Statement": [
                    Match.object_like(
                        {
                            "Principal": {"Service": "bedrock.amazonaws.com"},
                            "Condition": {
                                "StringEquals": {"aws:SourceAccount": {"Ref": "AWS::AccountId"}},
                                "ArnLike": Match.any_value(),
                            },
                        }
                    )
                ]
            }
        },
    )


def test_http_api_routes_and_cors(template: Template, resources: dict[str, Any]) -> None:
    routes = {r["Properties"]["RouteKey"] for r in of_type(resources, "AWS::ApiGatewayV2::Route").values()}
    assert routes == {
        "POST /crashes",
        "GET /crashes",
        "GET /crashes/{crash_id}",
        "GET /crashes/{crash_id}/payload",
        "POST /crashes/{crash_id}/resolve",
        "POST /demo/trigger/{scenario_id}",
    }
    template.has_resource_properties(
        "AWS::ApiGatewayV2::Api",
        {"CorsConfiguration": Match.object_like({"AllowHeaders": ["content-type", "x-btm-token"]})},
    )


def test_kb_min_score_from_context() -> None:
    app = cdk.App(context={"btmKbMinScore": "0.33"})
    stack = BtmStack(app, "BtmStack", env=cdk.Environment(account="111111111111", region="ap-southeast-2"))
    functions = btm_functions(dict(Template.from_stack(stack).to_json()["Resources"]))
    agent = next(f for f in functions.values() if f["Properties"]["FunctionName"] == "btm-diagnose-agent")
    assert agent["Properties"]["Environment"]["Variables"]["BTM_KB_MIN_SCORE"] == "0.33"
    with pytest.raises(ValueError, match="btmKbMinScore"):
        BtmStack(
            cdk.App(context={"btmKbMinScore": "7"}), "Bad", env=cdk.Environment(account="1", region="ap-southeast-2")
        )


def _flatten(value: Any) -> str:
    """Render a CFN string/Fn::Join into text, with tokens as <TOKEN>."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and "Fn::Join" in value:
        return "".join(_flatten(part) for part in value["Fn::Join"][1])
    return "<TOKEN>"


def _emitted_metric_names() -> set[str]:
    from pathlib import Path

    from shared.constants import DiagnosisSource

    names: set[str] = set()
    for path in Path("lambdas").rglob("*.py"):
        names.update(re.findall(r'add_metric\(\s*name="(\w+)"', path.read_text()))
    names.update(f"Diagnosis{s.value.title().replace('_', '')}" for s in DiagnosisSource)
    return names


def test_dashboard_plots_only_metrics_the_lambdas_emit(resources: dict[str, Any]) -> None:
    (dashboard,) = of_type(resources, "AWS::CloudWatch::Dashboard").values()
    assert dashboard["Properties"]["DashboardName"] == "BugTimeMachine"
    body = _flatten(dashboard["Properties"]["DashboardBody"])
    plotted = set(re.findall(r'"BugTimeMachine","(\w+)"', body))
    assert {"CrashIngested", "PiiBlocked", "DiagnosisAgent", "DiagnosisFallbackRules", "DiagnosisReused"} <= plotted
    assert plotted <= _emitted_metric_names(), plotted - _emitted_metric_names()


def test_alarms_exist_and_stay_silent_without_email(resources: dict[str, Any]) -> None:
    alarms = {
        v["Properties"]["AlarmName"]: v["Properties"] for v in of_type(resources, "AWS::CloudWatch::Alarm").values()
    }
    assert set(alarms) == {"btm-pii-blocked", "btm-pipeline-failed", "btm-agent-fallback-high", "btm-lambda-errors"}
    for props in alarms.values():
        assert props["TreatMissingData"] == "notBreaching"
        assert "AlarmActions" not in props
    assert not of_type(resources, "AWS::SNS::Topic")


def test_alarm_email_context_adds_sns_notifications() -> None:
    app = cdk.App(context={"btmAlarmEmail": "oncall@example.com"})
    stack = BtmStack(app, "BtmStack", env=cdk.Environment(account="111111111111", region="ap-southeast-2"))
    template = Template.from_stack(stack)
    template.resource_count_is("AWS::SNS::Topic", 1)
    template.has_resource_properties("AWS::SNS::Subscription", {"Protocol": "email", "Endpoint": "oncall@example.com"})
    for alarm in template.find_resources("AWS::CloudWatch::Alarm").values():
        assert len(alarm["Properties"]["AlarmActions"]) == 1


def test_dashboard_url_output(template: Template) -> None:
    outputs = template.to_json()["Outputs"]
    assert "#dashboards/dashboard/BugTimeMachine" in _flatten(outputs["DashboardUrl"]["Value"])


def test_knowledge_base_waits_for_its_role_policy_and_index(resources: dict[str, Any]) -> None:
    """Bedrock validates the role when the KB is created: the policy must already be attached."""
    ((kb_id, kb),) = of_type(resources, "AWS::Bedrock::KnowledgeBase").items()
    role = kb["Properties"]["RoleArn"]["Fn::GetAtt"][0]
    policies = {
        k for k, v in of_type(resources, "AWS::IAM::Policy").items() if {"Ref": role} in v["Properties"]["Roles"]
    }
    depends = set(kb.get("DependsOn", []))
    assert policies
    assert policies <= depends
    assert set(of_type(resources, "AWS::S3Vectors::Index")) <= depends
    (source,) = of_type(resources, "AWS::Bedrock::DataSource").values()
    assert kb_id in source.get("DependsOn", [])
    statements = [s for p in policies for s in resources[p]["Properties"]["PolicyDocument"]["Statement"]]
    actions = {a for s in statements for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])}
    assert {
        "bedrock:InvokeModel",
        "s3:GetObject",
        "s3:ListBucket",
        "s3vectors:PutVectors",
        "s3vectors:QueryVectors",
    } <= actions


# boto3 method → IAM action. HeadObject is authorised by s3:GetObject.
API_ACTIONS = {
    "get_item": "dynamodb:GetItem",
    "put_item": "dynamodb:PutItem",
    "update_item": "dynamodb:UpdateItem",
    "query": "dynamodb:Query",
    "put_object": "s3:PutObject",
    "get_object": "s3:GetObject",
    "head_object": "s3:GetObject",
    "delete_object": "s3:DeleteObject",
    "start_execution": "states:StartExecution",
    "send_task_success": "states:SendTaskSuccess",
    "send_task_failure": "states:SendTaskFailure",
    "get_secret_value": "secretsmanager:GetSecretValue",
    "start_ingestion_job": "bedrock:StartIngestionJob",
    "retrieve": "bedrock:Retrieve",
}
# Calls made inside libraries, invisible to a scan of our code.
LIBRARY_ACTIONS = {"diagnose_agent": {"bedrock:InvokeModelWithResponseStream"}}


def _called_actions(package: str) -> set[str]:
    import ast
    from pathlib import Path

    files = list(Path("lambdas", package).glob("*.py"))
    seen_shared: set[str] = set()
    actions: set[str] = set()
    while files:
        tree = ast.parse(files.pop().read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in API_ACTIONS:
                actions.add(API_ACTIONS[node.func.attr])
            modules: list[str] = []
            if isinstance(node, ast.ImportFrom) and node.module == "shared":
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("shared."):
                modules = [node.module.split(".")[1]]
            for module in modules:
                path = Path("shared", f"{module}.py")
                if module not in seen_shared and path.exists():
                    seen_shared.add(module)
                    files.append(path)
    return actions | LIBRARY_ACTIONS.get(package, set())


@pytest.mark.parametrize(
    ("package", "function_name"),
    [
        ("ingest", "btm-ingest"),
        ("verify_pii", "btm-verify-pii"),
        ("diagnose_agent", "btm-diagnose-agent"),
        ("sync_postmortem", "btm-sync-postmortem"),
    ],
)
def test_every_aws_call_in_the_code_is_granted(resources: dict[str, Any], package: str, function_name: str) -> None:
    called = _called_actions(package)
    granted = actions_of(role_statements(resources, function_name))
    assert called, f"scan found no AWS calls in {package}"
    assert called <= granted, f"{function_name} calls but is not granted: {sorted(called - granted)}"


def test_every_lambda_task_rides_out_concurrency_throttling(resources: dict[str, Any]) -> None:
    """On a 10-concurrency account, a throttled VerifyPII must not fall into the fail-closed path."""
    states = definition(resources)["States"]
    lambda_tasks = {
        name: state
        for name, state in states.items()
        # payload_response_only tasks name the function ARN itself (a token here); the
        # waitForTaskToken task uses the lambda:invoke integration.
        if state.get("Type") == "Task"
        and (state.get("Resource") == "TOKEN" or "lambda:invoke" in str(state.get("Resource", "")))
    }
    assert {"VerifyPII", "DiagnoseWithAgent", "SyncPostMortem"} <= set(lambda_tasks)
    for name, state in lambda_tasks.items():
        throttle = [r for r in state.get("Retry", []) if "Lambda.TooManyRequestsException" in r["ErrorEquals"]]
        assert throttle, f"{name} does not retry Lambda throttling"
        retry = throttle[0]
        waits = [
            min(retry["IntervalSeconds"] * retry["BackoffRate"] ** i, retry.get("MaxDelaySeconds", 1e9))
            for i in range(retry["MaxAttempts"])
        ]
        assert sum(waits) >= 60, f"{name} gives up on throttling after {sum(waits):.0f}s"


def test_region_defaults_agree_and_reach_every_lambda(resources: dict[str, Any]) -> None:
    from btm_infra import iam
    from shared import constants

    assert iam.DEFAULT_REGION == constants.DEFAULT_REGION
    for fn in btm_functions(resources).values():
        assert fn["Properties"]["Environment"]["Variables"]["BTM_REGION"] == iam.REGION


def test_lambda_errors_alarm_ignores_the_diagnose_fallback_signal(resources: dict[str, Any]) -> None:
    """DiagnosisAgentError is the designed hand-off to the fallback, not an outage (seen live)."""
    (alarm,) = [
        v
        for v in of_type(resources, "AWS::CloudWatch::Alarm").values()
        if v["Properties"]["AlarmName"] == "btm-lambda-errors"
    ]
    body = json.dumps(alarm["Properties"]["Metrics"])
    diagnose_id = next(
        k for k, v in btm_functions(resources).items() if v["Properties"]["FunctionName"] == "btm-diagnose-agent"
    )
    ingest_id = next(k for k, v in btm_functions(resources).items() if v["Properties"]["FunctionName"] == "btm-ingest")
    assert diagnose_id not in body
    assert ingest_id in body


def test_api_access_logs_carry_no_client_identifiers(resources: dict[str, Any]) -> None:
    (stage,) = of_type(resources, "AWS::ApiGatewayV2::Stage").values()
    settings = stage["Properties"]["AccessLogSettings"]
    log_format = json.loads(settings["Format"])
    assert log_format["route"] == "$context.routeKey"
    forbidden = ("sourceIp", "userAgent", "path", "querystring", "identity", "authorizer")
    assert not [v for v in log_format.values() if any(f.lower() in v.lower() for f in forbidden)]
    log_groups = of_type(resources, "AWS::Logs::LogGroup")
    target = settings["DestinationArn"]["Fn::GetAtt"][0]
    assert log_groups[target]["Properties"]["RetentionInDays"] == 7


def test_crash_table_has_point_in_time_recovery(resources: dict[str, Any]) -> None:
    (table,) = of_type(resources, "AWS::DynamoDB::Table").values()
    spec = table["Properties"]["PointInTimeRecoverySpecification"]
    assert spec["PointInTimeRecoveryEnabled"] is True


def test_fallback_alarm_can_fire_on_sparse_traffic(resources: dict[str, Any]) -> None:
    """Seen live: with an M-of-N alarm on 5-minute periods, 100 % fallback all day never alarmed."""
    alarm = next(
        a["Properties"]
        for a in of_type(resources, "AWS::CloudWatch::Alarm").values()
        if a["Properties"]["AlarmName"] == "btm-agent-fallback-high"
    )
    assert alarm["EvaluationPeriods"] == 1
    assert alarm["Threshold"] == 50
    expression = next(m for m in alarm["Metrics"] if "Expression" in m)
    assert ">= 2" in expression["Expression"]
    periods = {m["MetricStat"]["Period"] for m in alarm["Metrics"] if "MetricStat" in m}
    assert periods == {3600}


def test_small_functions_get_enough_cpu_for_fast_cold_starts(resources: dict[str, Any]) -> None:
    memory = {f["Properties"]["FunctionName"]: f["Properties"]["MemorySize"] for f in btm_functions(resources).values()}
    assert memory == {"btm-ingest": 512, "btm-verify-pii": 512, "btm-sync-postmortem": 512, "btm-diagnose-agent": 1024}
