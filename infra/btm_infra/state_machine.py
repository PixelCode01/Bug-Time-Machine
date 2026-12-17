"""btm-crash-pipeline: VerifyPII -> diagnosis -> wait for a verified fix -> post-mortem."""

from __future__ import annotations

from aws_cdk import Duration
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as tasks
from constructs import Construct

TRANSIENT_LAMBDA = [
    "Lambda.ServiceException",
    "Lambda.AWSLambdaException",
    "Lambda.SdkClientException",
]
# Concurrency throttling gets a longer budget (about 90 s): on a new account the Lambda
# concurrency limit can be 10, and running out of retries on VerifyPII would send a clean
# crash down the fail-closed PII_BLOCKED path just because capacity was busy.
LAMBDA_THROTTLED = ["Lambda.TooManyRequestsException"]
DDB_TRANSIENT = [
    "DynamoDB.ThrottlingException",
    "DynamoDB.ProvisionedThroughputExceededException",
    "DynamoDB.InternalServerErrorException",
]
FIX_WAIT = Duration.hours(48)

S = tasks.DynamoAttributeValue.from_string


def _retry_transient(task: sfn.TaskStateBase) -> None:
    task.add_retry(
        errors=LAMBDA_THROTTLED,
        interval=Duration.seconds(3),
        max_attempts=6,
        backoff_rate=2.0,
        max_delay=Duration.seconds(30),
        jitter_strategy=sfn.JitterType.FULL,
    )
    task.add_retry(
        errors=TRANSIENT_LAMBDA,
        interval=Duration.seconds(2),
        max_attempts=3,
        backoff_rate=2.0,
        jitter_strategy=sfn.JitterType.FULL,
    )


def _crash_key() -> dict[str, tasks.DynamoAttributeValue]:
    return {
        "pk": S(sfn.JsonPath.format("CRASH#{}", sfn.JsonPath.string_at("$.crash_id"))),
        "sk": S("META"),
    }


def build_definition(
    scope: Construct,
    *,
    table: dynamodb.ITable,
    crash_bucket: s3.IBucket,
    verify_fn: lambda_.IFunction,
    diagnose_fn: lambda_.IFunction,
    park_fn: lambda_.IFunction,
    postmortem_fn: lambda_.IFunction,
) -> sfn.IChainable:
    now = S(sfn.JsonPath.string_at("$$.State.EnteredTime"))

    # A block is the fail-closed path working as designed, so the execution ends Succeeded: ExecutionsFailed
    # (and the btm-pipeline-failed alarm) stays a signal of real breakage, and btm-pii-blocked pages for blocks.
    # Seen live: as a Fail state every canary also paged "pipeline failed". If marking or deleting errors, the
    # execution still fails.
    pii_blocked = sfn.Succeed(scope, "PII_BLOCKED", comment="Layer-2 PII verification failed closed; snapshot deleted")
    delete_snapshot = tasks.CallAwsService(
        scope,
        "DeleteBlockedSnapshot",
        service="s3",
        action="deleteObject",
        parameters={"Bucket": crash_bucket.bucket_name, "Key": sfn.JsonPath.string_at("$.snapshot_key")},
        iam_action="s3:DeleteObject",
        iam_resources=[crash_bucket.arn_for_objects("crashes/*")],
        result_path=sfn.JsonPath.DISCARD,
        task_timeout=sfn.Timeout.duration(Duration.seconds(10)),
    )
    delete_snapshot.add_retry(errors=["S3.S3Exception"], interval=Duration.seconds(1), max_attempts=3, backoff_rate=2.0)
    block_incomplete = sfn.Fail(
        scope,
        "PII_BLOCK_INCOMPLETE",
        error="PII_BLOCK_INCOMPLETE",
        cause="Marking the crash PII_BLOCKED or deleting its snapshot failed; check the crashes/ object by hand",
    )
    block_complete = (
        sfn.Choice(scope, "BlockComplete")
        .when(
            sfn.Condition.or_(sfn.Condition.is_present("$.mark_error"), sfn.Condition.is_present("$.delete_error")),
            block_incomplete,
        )
        .otherwise(pii_blocked)
    )
    delete_snapshot.add_catch(block_complete, errors=["States.ALL"], result_path="$.delete_error")
    delete_snapshot.next(block_complete)

    mark_blocked = tasks.DynamoUpdateItem(
        scope,
        "MarkPiiBlocked",
        table=table,
        key=_crash_key(),
        update_expression=(
            "SET #status = :blocked, pii_verdict = :verdict, updated_at = :now, "
            "history = list_append(if_not_exists(history, :empty), :h)"
        ),
        condition_expression="#status IN (:captured, :blocked)",
        expression_attribute_names={"#status": "status"},
        expression_attribute_values={
            ":blocked": S("PII_BLOCKED"),
            ":captured": S("CAPTURED"),
            ":verdict": S("BLOCKED"),
            ":now": now,
            ":empty": tasks.DynamoAttributeValue.from_list([]),
            ":h": tasks.DynamoAttributeValue.from_list(
                [
                    tasks.DynamoAttributeValue.from_map(
                        {"status": S("PII_BLOCKED"), "at": now, "actor": S("stepfunctions")}
                    )
                ]
            ),
        },
        result_path=sfn.JsonPath.DISCARD,
        task_timeout=sfn.Timeout.duration(Duration.seconds(10)),
    )
    mark_blocked.add_retry(errors=DDB_TRANSIENT, interval=Duration.seconds(1), max_attempts=3, backoff_rate=2.0)
    mark_blocked.add_catch(delete_snapshot, errors=["States.ALL"], result_path="$.mark_error")
    mark_blocked.next(delete_snapshot)

    resolved = sfn.Succeed(scope, "Resolved")
    postmortem_failed = sfn.Fail(scope, "POSTMORTEM_FAILED", error="POSTMORTEM_FAILED")
    sync_postmortem = tasks.LambdaInvoke(
        scope,
        "SyncPostMortem",
        lambda_function=postmortem_fn,
        payload=sfn.TaskInput.from_object(
            {"crash_id": sfn.JsonPath.string_at("$.crash_id"), "resolution": sfn.JsonPath.object_at("$.fix")}
        ),
        payload_response_only=True,
        retry_on_service_exceptions=False,
        result_path="$.postmortem",
        task_timeout=sfn.Timeout.duration(Duration.seconds(90)),
    )
    _retry_transient(sync_postmortem)
    sync_postmortem.add_catch(postmortem_failed, errors=["States.ALL"], result_path="$.pm_error")
    sync_postmortem.next(resolved)

    fix_timeout = sfn.Fail(scope, "FIX_TIMEOUT", error="FIX_TIMEOUT")
    fix_not_verified = sfn.Fail(scope, "FIX_NOT_VERIFIED", error="FIX_NOT_VERIFIED")
    mark_timed_out = tasks.DynamoUpdateItem(
        scope,
        "MarkFixTimedOut",
        table=table,
        key=_crash_key(),
        update_expression="SET last_error = :e, updated_at = :now",
        condition_expression="#status = :awaiting",
        expression_attribute_names={"#status": "status"},
        expression_attribute_values={":e": S("FIX_TIMEOUT"), ":now": now, ":awaiting": S("AWAITING_FIX")},
        result_path=sfn.JsonPath.DISCARD,
        task_timeout=sfn.Timeout.duration(Duration.seconds(10)),
    )
    mark_timed_out.add_retry(errors=DDB_TRANSIENT, interval=Duration.seconds(1), max_attempts=3, backoff_rate=2.0)
    mark_timed_out.add_catch(fix_timeout, errors=["States.ALL"])
    mark_timed_out.next(fix_timeout)

    wait_for_fix = tasks.LambdaInvoke(
        scope,
        "WaitForFixVerification",
        lambda_function=park_fn,
        integration_pattern=sfn.IntegrationPattern.WAIT_FOR_TASK_TOKEN,
        payload=sfn.TaskInput.from_object(
            {
                "action": "park_task_token",
                "crash_id": sfn.JsonPath.string_at("$.crash_id"),
                "task_token": sfn.JsonPath.task_token,
            }
        ),
        retry_on_service_exceptions=False,
        result_path="$.fix",
        task_timeout=sfn.Timeout.duration(FIX_WAIT),
    )
    _retry_transient(wait_for_fix)
    wait_for_fix.add_catch(mark_timed_out, errors=["States.Timeout"], result_path="$.fix_error")
    wait_for_fix.add_catch(fix_not_verified, errors=["States.ALL"], result_path="$.fix_error")
    wait_for_fix.next(sync_postmortem)

    diagnosis_failed = sfn.Fail(scope, "DIAGNOSIS_FAILED", error="DIAGNOSIS_FAILED")
    fallback = tasks.LambdaInvoke(
        scope,
        "DeterministicFallbackDiagnosis",
        lambda_function=diagnose_fn,
        payload=sfn.TaskInput.from_object(
            {
                "crash_id": sfn.JsonPath.string_at("$.crash_id"),
                "mode": "fallback",
                "agent_error": sfn.JsonPath.string_at("$.agent_error.Error"),
            }
        ),
        payload_response_only=True,
        retry_on_service_exceptions=False,
        result_path="$.diagnosis",
        task_timeout=sfn.Timeout.duration(Duration.seconds(30)),
    )
    _retry_transient(fallback)
    fallback.add_catch(diagnosis_failed, errors=["States.ALL"], result_path="$.fallback_error")
    fallback.next(wait_for_fix)

    diagnose = tasks.LambdaInvoke(
        scope,
        "DiagnoseWithAgent",
        lambda_function=diagnose_fn,
        payload=sfn.TaskInput.from_object({"crash_id": sfn.JsonPath.string_at("$.crash_id"), "mode": "agent"}),
        payload_response_only=True,
        retry_on_service_exceptions=False,
        result_path="$.diagnosis",
        task_timeout=sfn.Timeout.duration(Duration.seconds(150)),
    )
    _retry_transient(diagnose)
    diagnose.add_retry(
        errors=["BedrockThrottledError"],
        interval=Duration.seconds(5),
        max_attempts=2,
        backoff_rate=2.0,
        max_delay=Duration.seconds(30),
        jitter_strategy=sfn.JitterType.FULL,
    )
    diagnose.add_catch(fallback, errors=["States.ALL"], result_path="$.agent_error")
    diagnose.next(wait_for_fix)

    verdict = (
        sfn.Choice(scope, "PiiVerdict")
        .when(
            sfn.Condition.and_(
                sfn.Condition.is_present("$.pii.verdict"),
                sfn.Condition.string_equals("$.pii.verdict", "CLEAN"),
            ),
            diagnose,
        )
        .otherwise(mark_blocked)
    )

    verify = tasks.LambdaInvoke(
        scope,
        "VerifyPII",
        lambda_function=verify_fn,
        payload=sfn.TaskInput.from_object(
            {
                "crash_id": sfn.JsonPath.string_at("$.crash_id"),
                "snapshot_key": sfn.JsonPath.string_at("$.snapshot_key"),
            }
        ),
        payload_response_only=True,
        retry_on_service_exceptions=False,
        result_path="$.pii",
        task_timeout=sfn.Timeout.duration(Duration.seconds(45)),
    )
    _retry_transient(verify)
    verify.add_catch(mark_blocked, errors=["States.ALL"], result_path="$.error")
    return verify.next(verdict)
