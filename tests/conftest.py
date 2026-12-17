from __future__ import annotations

import copy
import json
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import boto3
import pytest

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "lambdas" / "ingest" / "fixtures"
CRASH_BUCKET = "btm-test-crashes"
KB_DOCS_BUCKET = "btm-test-kb-docs"
TABLE_NAME = "BtmCrashes"
API_TOKEN = "test-token-0123456789abcdef"

os.environ.update(
    {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_SESSION_TOKEN": "testing",
        "AWS_DEFAULT_REGION": "ap-southeast-2",
        "AWS_REGION": "ap-southeast-2",
        "POWERTOOLS_TRACE_DISABLED": "true",
        "POWERTOOLS_METRICS_NAMESPACE": "BugTimeMachine",
        "POWERTOOLS_SERVICE_NAME": "btm-test",
        "POWERTOOLS_DEV": "false",
        "BTM_TABLE_NAME": TABLE_NAME,
        "BTM_CRASH_BUCKET": CRASH_BUCKET,
        "BTM_KB_DOCS_BUCKET": KB_DOCS_BUCKET,
        "BTM_STATE_MACHINE_ARN": "arn:aws:states:ap-southeast-2:111111111111:stateMachine:btm-crash-pipeline",
        "BTM_ENABLE_DEMO_TRIGGER": "true",
        "BTM_KB_ID": "KBTEST1234",
        "BTM_KB_DATA_SOURCE_ID": "DSTEST1234",
        "BTM_MODEL_ID": "global.anthropic.claude-sonnet-4-6",
        "BTM_KB_MIN_SCORE": "0.40",
        "BTM_SOURCE_ONLY_ASSETS": "1",
        "BTM_CAPTURE_ENABLED": "true",
        "BTM_API_URL": "",
        "BTM_API_TOKEN": "",
        "BTM_CONFIG_PATH": "/nonexistent/btm-test-config.toml",
    }
)


def load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / f"{name}.json").read_text("utf-8"))


def raw_report(name: str = "checkout-gst-decimal") -> dict[str, Any]:
    report = load_fixture(name)
    report["captured_at"] = "2026-12-18T10:15:02.087Z"
    return report


def snapshot_dict(
    name: str = "checkout-gst-decimal", crash_id: str = "crs_20261218T101502Z_9f3a1c2b"
) -> dict[str, Any]:
    from shared.ids import fingerprint
    from shared.models import CrashReport
    from shared.scrubber import scrub_report

    report = CrashReport.model_validate(scrub_report(raw_report(name)))
    data = report.model_dump(mode="json")
    data.update(
        crash_id=crash_id,
        ingested_at="2026-12-18T10:15:02.311Z",
        fingerprint=fingerprint(report.exception.type, report.exception.frames),
    )
    return data


@pytest.fixture
def s1_snapshot() -> dict[str, Any]:
    return snapshot_dict()


@dataclass
class LambdaContext:
    function_name: str = "btm-test"
    memory_limit_in_mb: int = 256
    invoked_function_arn: str = "arn:aws:lambda:ap-southeast-2:111111111111:function:btm-test"
    aws_request_id: str = "req-test-0001"
    log_group_name: str = "/aws/lambda/btm-test"
    log_stream_name: str = "test"

    def get_remaining_time_in_millis(self) -> int:
        return 30_000


@pytest.fixture
def lambda_context() -> LambdaContext:
    return LambdaContext()


@dataclass
class FakeStepFunctions:
    started: list[dict[str, Any]] = field(default_factory=list)
    successes: list[dict[str, Any]] = field(default_factory=list)
    fail_with: str | None = None

    def start_execution(self, **kwargs: Any) -> dict[str, Any]:
        self.started.append(kwargs)
        arn = kwargs["stateMachineArn"].replace(":stateMachine:", ":execution:") + f":{kwargs['name']}"
        return {"executionArn": arn, "startDate": "now"}

    def send_task_success(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail_with:
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": self.fail_with, "Message": "x"}}, "SendTaskSuccess")
        self.successes.append(kwargs)
        return {}


@dataclass
class AwsEnv:
    s3: Any
    table: Any
    sfn: FakeStepFunctions
    extra_clients: dict[str, Any]


@pytest.fixture
def aws_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[AwsEnv]:
    from moto import mock_aws

    from shared import aws

    with mock_aws():
        aws.reset()
        s3 = boto3.client("s3", region_name="ap-southeast-2")
        for bucket in (CRASH_BUCKET, KB_DOCS_BUCKET):
            s3.create_bucket(Bucket=bucket, CreateBucketConfiguration={"LocationConstraint": "ap-southeast-2"})
        ddb = boto3.resource("dynamodb", region_name="ap-southeast-2")
        projection = {"ProjectionType": "ALL"}
        table = ddb.create_table(
            TableName=TABLE_NAME,
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": n, "AttributeType": "S"} for n in ("pk", "sk", "status", "created_at", "fingerprint")
            ],
            BillingMode="PAY_PER_REQUEST",
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "StatusCreatedIndex",
                    "KeySchema": [
                        {"AttributeName": "status", "KeyType": "HASH"},
                        {"AttributeName": "created_at", "KeyType": "RANGE"},
                    ],
                    "Projection": projection,
                },
                {
                    "IndexName": "FingerprintIndex",
                    "KeySchema": [
                        {"AttributeName": "fingerprint", "KeyType": "HASH"},
                        {"AttributeName": "created_at", "KeyType": "RANGE"},
                    ],
                    "Projection": projection,
                },
            ],
        )
        secrets = boto3.client("secretsmanager", region_name="ap-southeast-2")
        secret_arn = secrets.create_secret(Name="btm/api-token", SecretString=API_TOKEN)["ARN"]
        monkeypatch.setenv("BTM_TOKEN_SECRET_ARN", secret_arn)

        sfn = FakeStepFunctions()
        extra: dict[str, Any] = {"stepfunctions": sfn}
        real_client = aws.client

        def client(service: str) -> Any:
            return extra[service] if service in extra else real_client(service)

        monkeypatch.setattr(aws, "client", client)
        yield AwsEnv(s3=s3, table=table, sfn=sfn, extra_clients=extra)
        real_client.cache_clear()
        aws.table.cache_clear()


def put_crash(env: AwsEnv, crash_id: str, status: str, **fields: Any) -> dict[str, Any]:
    from shared.ddb import crash_key, to_ddb

    item = {
        **crash_key(crash_id),
        "crash_id": crash_id,
        "status": status,
        "created_at": fields.pop("created_at", "2026-12-18T10:15:02.311Z"),
        "updated_at": "2026-12-18T10:15:02.311Z",
        "service_name": "checkout-orders",
        "route": "POST /checkout",
        "exception_type": "TypeError",
        "exception_message": "unsupported operand type(s) for *: 'decimal.Decimal' and 'float'",
        "fingerprint": fields.pop("fingerprint", "5d0c2a7e91b4f388"),
        "git_sha": "unknown",
        "snapshot_key": f"crashes/{crash_id}.json",
        "history": [{"status": "CAPTURED", "at": "2026-12-18T10:15:02.311Z", "actor": "btm-ingest"}],
        "expires_at": 1_900_000_000,
        **fields,
    }
    env.table.put_item(Item=to_ddb(copy.deepcopy(item)))
    return item


def put_snapshot(env: AwsEnv, snapshot: dict[str, Any]) -> bytes:
    data = json.dumps(snapshot).encode()
    env.s3.put_object(Bucket=CRASH_BUCKET, Key=f"crashes/{snapshot['crash_id']}.json", Body=data)
    return data


def http_event(
    method: str,
    path: str,
    *,
    body: Any = None,
    token: str | None = API_TOKEN,
    query: dict[str, str] | None = None,
    raw_body: str | None = None,
) -> dict[str, Any]:
    headers = {"content-type": "application/json"}
    if token is not None:
        headers["x-btm-token"] = token
    text = raw_body if raw_body is not None else (json.dumps(body) if body is not None else None)
    return {
        "version": "2.0",
        "routeKey": "$default",
        "rawPath": path,
        "rawQueryString": "&".join(f"{k}={v}" for k, v in (query or {}).items()),
        "headers": headers,
        "queryStringParameters": query,
        "requestContext": {
            "accountId": "111111111111",
            "apiId": "api",
            "domainName": "api.execute-api.ap-southeast-2.amazonaws.com",
            "http": {"method": method, "path": path, "protocol": "HTTP/1.1", "sourceIp": "127.0.0.1", "userAgent": "t"},
            "requestId": "req",
            "routeKey": "$default",
            "stage": "$default",
            "time": "18/Dec/2026:10:15:02 +0000",
            "timeEpoch": 1_766_052_902_000,
        },
        "body": text,
        "isBase64Encoded": False,
    }
