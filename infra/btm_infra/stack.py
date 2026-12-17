from __future__ import annotations

import json
from typing import Any

from aws_cdk import (
    Annotations,
    Aws,
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
)
from aws_cdk import aws_apigatewayv2 as apigwv2
from aws_cdk import aws_apigatewayv2_integrations as integrations
from aws_cdk import aws_bedrock as bedrock
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3vectors as s3vectors
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_stepfunctions as sfn
from constructs import Construct

from btm_infra.iam import REGION, model_invoke_statement
from btm_infra.nag import apply_suppressions
from btm_infra.observability import DASHBOARD_NAME, Observability
from btm_infra.packaging import asset_dir
from btm_infra.state_machine import build_definition

STATE_MACHINE_NAME = "btm-crash-pipeline"
TITAN_EMBED_V2 = "amazon.titan-embed-text-v2:0"
DEFAULT_MODEL_ID = "global.anthropic.claude-sonnet-4-6"
DEFAULT_MODEL_BASE_ID = "anthropic.claude-sonnet-4-6"
DEFAULT_KB_MIN_SCORE = 0.40
# Lambda CPU scales with memory. At 256 MB, cold starts measured live were ~1.5 s init + ~2.5 s
# first run for ingest (the first test-crash click); 512 MB roughly doubles the CPU for those
# few seconds. Warm requests are short, so the cost difference is negligible.
SMALL_FN_MEMORY_MB = 512
DEFAULT_DASHBOARD_ORIGINS = ["http://localhost:8787", "http://127.0.0.1:8787"]
# Route templates and timings only: no source IP, user agent, path parameters or query strings.
API_ACCESS_LOG_FORMAT = {
    "requestId": "$context.requestId",
    "time": "$context.requestTime",
    "route": "$context.routeKey",
    "status": "$context.status",
    "latencyMs": "$context.responseLatency",
    "integrationLatencyMs": "$context.integrationLatency",
    "responseLength": "$context.responseLength",
    "integrationError": "$context.integrationErrorMessage",
}


def _bucket(scope: Construct, logical_id: str, **extra: Any) -> s3.Bucket:
    return s3.Bucket(
        scope,
        logical_id,
        block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
        encryption=s3.BucketEncryption.S3_MANAGED,
        enforce_ssl=True,
        versioned=False,
        removal_policy=RemovalPolicy.DESTROY,
        auto_delete_objects=True,
        **extra,
    )


class BtmStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs: Any) -> None:
        super().__init__(scope, construct_id, **kwargs)
        model_id = str(self.node.try_get_context("btmModelId") or DEFAULT_MODEL_ID)
        model_base_id = str(self.node.try_get_context("btmModelBaseId") or DEFAULT_MODEL_BASE_ID)
        origins = self.node.try_get_context("btmDashboardOrigins") or DEFAULT_DASHBOARD_ORIGINS
        min_score = float(self.node.try_get_context("btmKbMinScore") or DEFAULT_KB_MIN_SCORE)
        alarm_email = self.node.try_get_context("btmAlarmEmail") or None
        if not 0.0 <= min_score <= 1.0:
            raise ValueError("btmKbMinScore must be between 0 and 1")

        crash_bucket = _bucket(
            self,
            "CrashSnapshotsBucket",
            lifecycle_rules=[s3.LifecycleRule(id="expire-crashes", prefix="crashes/", expiration=Duration.days(7))],
        )
        kb_docs_bucket = _bucket(self, "KbDocsBucket")

        table = dynamodb.Table(
            self,
            "CrashesTable",
            table_name="BtmCrashes",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="expires_at",
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            removal_policy=RemovalPolicy.DESTROY,
        )
        table.add_global_secondary_index(
            index_name="StatusCreatedIndex",
            partition_key=dynamodb.Attribute(name="status", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="created_at", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.INCLUDE,
            non_key_attributes=[
                "crash_id",
                "service_name",
                "route",
                "exception_type",
                "diagnosis_source",
                "updated_at",
                "scenario_id",
                "fingerprint",
            ],
        )
        table.add_global_secondary_index(
            index_name="FingerprintIndex",
            partition_key=dynamodb.Attribute(name="fingerprint", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="created_at", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.INCLUDE,
            non_key_attributes=["crash_id", "status", "resolution", "resolved_at", "postmortem_s3_uri"],
        )

        api_token = secretsmanager.Secret(
            self,
            "ApiTokenSecret",
            secret_name="btm/api-token",
            generate_secret_string=secretsmanager.SecretStringGenerator(
                password_length=40, exclude_punctuation=True, include_space=False
            ),
            removal_policy=RemovalPolicy.DESTROY,
        )

        knowledge_base, data_source, vector_index = self._knowledge_base(kb_docs_bucket)
        kb_arn = knowledge_base.attr_knowledge_base_arn

        # A deterministic ARN breaks the cycle state machine -> ingest fn -> policy -> state machine.
        state_machine_arn = f"arn:aws:states:{REGION}:{Aws.ACCOUNT_ID}:stateMachine:{STATE_MACHINE_NAME}"
        crash_objects = crash_bucket.arn_for_objects("crashes/*")

        ingest_fn = self._function(
            "IngestFn",
            "btm-ingest",
            "ingest",
            memory=SMALL_FN_MEMORY_MB,
            timeout=10,
            env={
                "BTM_TABLE_NAME": table.table_name,
                "BTM_CRASH_BUCKET": crash_bucket.bucket_name,
                "BTM_STATE_MACHINE_ARN": state_machine_arn,
                "BTM_TOKEN_SECRET_ARN": api_token.secret_arn,
                "BTM_ENABLE_DEMO_TRIGGER": "true",
                "BTM_SNAPSHOT_MAX_BYTES": "262144",
                "BTM_RECORD_TTL_DAYS": "30",
            },
        )
        ingest_fn.add_to_role_policy(
            iam.PolicyStatement(
                sid="CrashObjectsReadWrite", actions=["s3:PutObject", "s3:GetObject"], resources=[crash_objects]
            )
        )
        ingest_fn.add_to_role_policy(
            iam.PolicyStatement(
                sid="CrashTable",
                actions=["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:GetItem", "dynamodb:Query"],
                resources=[table.table_arn, f"{table.table_arn}/index/StatusCreatedIndex"],
            )
        )
        ingest_fn.add_to_role_policy(
            iam.PolicyStatement(
                sid="PipelineControl",
                actions=["states:StartExecution", "states:SendTaskSuccess", "states:SendTaskFailure"],
                resources=[state_machine_arn],
            )
        )
        api_token.grant_read(ingest_fn)

        verify_fn = self._function(
            "VerifyPiiFn",
            "btm-verify-pii",
            "verify_pii",
            memory=SMALL_FN_MEMORY_MB,
            timeout=30,
            env={
                "BTM_TABLE_NAME": table.table_name,
                "BTM_CRASH_BUCKET": crash_bucket.bucket_name,
                "BTM_SNAPSHOT_MAX_BYTES": "262144",
            },
        )
        verify_fn.add_to_role_policy(
            iam.PolicyStatement(sid="ReadCrashObjects", actions=["s3:GetObject"], resources=[crash_objects])
        )
        verify_fn.add_to_role_policy(
            iam.PolicyStatement(sid="CrashStatus", actions=["dynamodb:UpdateItem"], resources=[table.table_arn])
        )

        diagnose_fn = self._function(
            "DiagnoseAgentFn",
            "btm-diagnose-agent",
            "diagnose_agent",
            memory=1024,
            timeout=120,
            env={
                "BTM_TABLE_NAME": table.table_name,
                "BTM_CRASH_BUCKET": crash_bucket.bucket_name,
                "BTM_KB_ID": knowledge_base.attr_knowledge_base_id,
                "BTM_MODEL_ID": model_id,
                "BTM_KB_MIN_SCORE": f"{min_score:.2f}",
                "BTM_KB_TOP_K": "5",
                "BTM_AGENT_MAX_TOKENS": "2048",
                "BTM_DIAGNOSIS_REUSE_MINUTES": "30",
            },
        )
        diagnose_fn.add_to_role_policy(
            iam.PolicyStatement(sid="ReadCrashObjects", actions=["s3:GetObject"], resources=[crash_objects])
        )
        diagnose_fn.add_to_role_policy(
            iam.PolicyStatement(
                sid="CrashTable", actions=["dynamodb:GetItem", "dynamodb:UpdateItem"], resources=[table.table_arn]
            )
        )
        diagnose_fn.add_to_role_policy(
            iam.PolicyStatement(
                sid="PriorIncidents",
                actions=["dynamodb:Query"],
                resources=[f"{table.table_arn}/index/FingerprintIndex"],
            )
        )
        diagnose_fn.add_to_role_policy(
            iam.PolicyStatement(sid="RetrieveRunbooks", actions=["bedrock:Retrieve"], resources=[kb_arn])
        )
        diagnose_fn.add_to_role_policy(model_invoke_statement(model_id, model_base_id))

        postmortem_fn = self._function(
            "SyncPostMortemFn",
            "btm-sync-postmortem",
            "sync_postmortem",
            memory=SMALL_FN_MEMORY_MB,
            timeout=60,
            env={
                "BTM_TABLE_NAME": table.table_name,
                "BTM_KB_DOCS_BUCKET": kb_docs_bucket.bucket_name,
                "BTM_KB_ID": knowledge_base.attr_knowledge_base_id,
                "BTM_KB_DATA_SOURCE_ID": data_source.attr_data_source_id,
            },
        )
        postmortem_fn.add_to_role_policy(
            iam.PolicyStatement(
                sid="CrashTable", actions=["dynamodb:GetItem", "dynamodb:UpdateItem"], resources=[table.table_arn]
            )
        )
        postmortem_fn.add_to_role_policy(
            iam.PolicyStatement(
                sid="WritePostMortems",
                actions=["s3:PutObject"],
                resources=[kb_docs_bucket.arn_for_objects("postmortems/*")],
            )
        )
        postmortem_fn.add_to_role_policy(
            iam.PolicyStatement(sid="StartKbIngestion", actions=["bedrock:StartIngestionJob"], resources=[kb_arn])
        )

        pipeline_logs = logs.LogGroup(
            self,
            "PipelineLogs",
            log_group_name=f"/aws/vendedlogs/states/{STATE_MACHINE_NAME}",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        pipeline = sfn.StateMachine(
            self,
            "CrashPipeline",
            state_machine_name=STATE_MACHINE_NAME,
            state_machine_type=sfn.StateMachineType.STANDARD,
            definition_body=sfn.DefinitionBody.from_chainable(
                build_definition(
                    self,
                    table=table,
                    crash_bucket=crash_bucket,
                    verify_fn=verify_fn,
                    diagnose_fn=diagnose_fn,
                    park_fn=ingest_fn,
                    postmortem_fn=postmortem_fn,
                )
            ),
            timeout=Duration.hours(50),
            tracing_enabled=True,
            # Execution data would put task tokens and crash ids in CloudWatch.
            logs=sfn.LogOptions(destination=pipeline_logs, level=sfn.LogLevel.ALL, include_execution_data=False),
            removal_policy=RemovalPolicy.DESTROY,
        )

        http_api = apigwv2.HttpApi(
            self,
            "BtmHttpApi",
            api_name="btm-http-api",
            cors_preflight=apigwv2.CorsPreflightOptions(
                allow_origins=list(origins),
                allow_methods=[
                    apigwv2.CorsHttpMethod.GET,
                    apigwv2.CorsHttpMethod.POST,
                    apigwv2.CorsHttpMethod.OPTIONS,
                ],
                allow_headers=["content-type", "x-btm-token"],
                expose_headers=["x-btm-crash-id"],
                max_age=Duration.hours(1),
            ),
        )
        default_stage = http_api.default_stage
        if default_stage is not None:
            cfn_stage = default_stage.node.default_child
            if isinstance(cfn_stage, apigwv2.CfnStage):
                cfn_stage.default_route_settings = apigwv2.CfnStage.RouteSettingsProperty(
                    throttling_rate_limit=20, throttling_burst_limit=40
                )
                access_logs = logs.LogGroup(
                    self,
                    "ApiAccessLogs",
                    log_group_name="/aws/vendedlogs/apigateway/btm-http-api",
                    retention=logs.RetentionDays.ONE_WEEK,
                    removal_policy=RemovalPolicy.DESTROY,
                )
                cfn_stage.access_log_settings = apigwv2.CfnStage.AccessLogSettingsProperty(
                    destination_arn=access_logs.log_group_arn, format=json.dumps(API_ACCESS_LOG_FORMAT)
                )
        integration = integrations.HttpLambdaIntegration("IngestIntegration", ingest_fn)
        routes = [
            ("/crashes", apigwv2.HttpMethod.POST),
            ("/crashes", apigwv2.HttpMethod.GET),
            ("/crashes/{crash_id}", apigwv2.HttpMethod.GET),
            ("/crashes/{crash_id}/payload", apigwv2.HttpMethod.GET),
            ("/crashes/{crash_id}/resolve", apigwv2.HttpMethod.POST),
            ("/demo/trigger/{scenario_id}", apigwv2.HttpMethod.POST),
        ]
        for path, method in routes:
            http_api.add_routes(path=path, methods=[method], integration=integration)

        Observability(
            self,
            "Observability",
            ingest_fn=ingest_fn,
            verify_fn=verify_fn,
            diagnose_fn=diagnose_fn,
            postmortem_fn=postmortem_fn,
            pipeline=pipeline,
            alarm_email=str(alarm_email) if alarm_email else None,
        )

        outputs = {
            "ApiUrl": http_api.api_endpoint,
            "ReplaysBucketName": crash_bucket.bucket_name,
            "RunbooksBucketName": kb_docs_bucket.bucket_name,
            "KnowledgeBaseId": knowledge_base.attr_knowledge_base_id,
            "DataSourceId": data_source.attr_data_source_id,
            "StateMachineArn": pipeline.state_machine_arn,
            "TableName": table.table_name,
            "VectorBucketName": f"btm-kb-vectors-{Aws.ACCOUNT_ID}",
            "VectorIndexArn": vector_index.attr_index_arn,
            "ApiTokenSecretArn": api_token.secret_arn,
            "DiagnoseAgentFnName": diagnose_fn.function_name,
            "DashboardUrl": (
                f"https://{REGION}.console.aws.amazon.com/cloudwatch/home?region={REGION}"
                f"#dashboards/dashboard/{DASHBOARD_NAME}"
            ),
        }
        for key, value in outputs.items():
            CfnOutput(self, key, value=value)
        apply_suppressions(self, model_base_id)

    def _knowledge_base(
        self, docs_bucket: s3.Bucket
    ) -> tuple[bedrock.CfnKnowledgeBase, bedrock.CfnDataSource, s3vectors.CfnIndex]:
        vector_bucket = s3vectors.CfnVectorBucket(
            self, "KbVectorBucket", vector_bucket_name=f"btm-kb-vectors-{Aws.ACCOUNT_ID}"
        )
        vector_bucket.apply_removal_policy(RemovalPolicy.DESTROY)
        vector_index = s3vectors.CfnIndex(
            self,
            "KbVectorIndex",
            vector_bucket_arn=vector_bucket.attr_vector_bucket_arn,
            index_name="btm-runbooks-index",
            data_type="float32",
            dimension=1024,
            distance_metric="cosine",
            metadata_configuration=s3vectors.CfnIndex.MetadataConfigurationProperty(
                # Bedrock chunk text exceeds the 2 KB filterable-metadata cap.
                non_filterable_metadata_keys=["AMAZON_BEDROCK_TEXT", "AMAZON_BEDROCK_METADATA"]
            ),
        )
        vector_index.apply_removal_policy(RemovalPolicy.DESTROY)
        vector_index.add_resource_dependency(vector_bucket)

        role = iam.Role(
            self,
            "KbServiceRole",
            assumed_by=iam.ServicePrincipal(
                "bedrock.amazonaws.com",
                conditions={
                    "StringEquals": {"aws:SourceAccount": Aws.ACCOUNT_ID},
                    "ArnLike": {"aws:SourceArn": f"arn:aws:bedrock:{REGION}:{Aws.ACCOUNT_ID}:knowledge-base/*"},
                },
            ),
        )
        role.apply_removal_policy(RemovalPolicy.DESTROY)
        role.add_to_policy(
            iam.PolicyStatement(
                sid="EmbedWithTitanV2",
                actions=["bedrock:InvokeModel"],
                resources=[f"arn:aws:bedrock:{REGION}::foundation-model/{TITAN_EMBED_V2}"],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadKbDocs", actions=["s3:GetObject"], resources=[docs_bucket.arn_for_objects("*")]
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(sid="ListKbDocs", actions=["s3:ListBucket"], resources=[docs_bucket.bucket_arn])
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="S3VectorsIndexRW",
                actions=[
                    "s3vectors:PutVectors",
                    "s3vectors:GetVectors",
                    "s3vectors:DeleteVectors",
                    "s3vectors:QueryVectors",
                    "s3vectors:GetIndex",
                ],
                resources=[vector_index.attr_index_arn],
            )
        )

        kb = bedrock.CfnKnowledgeBase(
            self,
            "BtmKnowledgeBase",
            name="btm-runbooks-kb",
            description="BTM runbooks and post-mortems (S3 Vectors)",
            role_arn=role.role_arn,
            knowledge_base_configuration=bedrock.CfnKnowledgeBase.KnowledgeBaseConfigurationProperty(
                type="VECTOR",
                vector_knowledge_base_configuration=bedrock.CfnKnowledgeBase.VectorKnowledgeBaseConfigurationProperty(
                    embedding_model_arn=f"arn:aws:bedrock:{REGION}::foundation-model/{TITAN_EMBED_V2}",
                    embedding_model_configuration=bedrock.CfnKnowledgeBase.EmbeddingModelConfigurationProperty(
                        bedrock_embedding_model_configuration=bedrock.CfnKnowledgeBase.BedrockEmbeddingModelConfigurationProperty(
                            dimensions=1024, embedding_data_type="FLOAT32"
                        )
                    ),
                ),
            ),
            storage_configuration=bedrock.CfnKnowledgeBase.StorageConfigurationProperty(
                type="S3_VECTORS",
                s3_vectors_configuration=bedrock.CfnKnowledgeBase.S3VectorsConfigurationProperty(
                    index_arn=vector_index.attr_index_arn
                ),
            ),
        )
        kb.apply_removal_policy(RemovalPolicy.DESTROY)
        kb.add_resource_dependency(vector_index)
        # Bedrock checks the role's permissions at create time, so wait for its policy too.
        kb.node.add_dependency(role)

        data_source = bedrock.CfnDataSource(
            self,
            "BtmKbDataSource",
            knowledge_base_id=kb.attr_knowledge_base_id,
            name="btm-kb-docs",
            data_deletion_policy="RETAIN",
            data_source_configuration=bedrock.CfnDataSource.DataSourceConfigurationProperty(
                type="S3",
                s3_configuration=bedrock.CfnDataSource.S3DataSourceConfigurationProperty(
                    bucket_arn=docs_bucket.bucket_arn
                ),
            ),
            vector_ingestion_configuration=bedrock.CfnDataSource.VectorIngestionConfigurationProperty(
                chunking_configuration=bedrock.CfnDataSource.ChunkingConfigurationProperty(
                    chunking_strategy="FIXED_SIZE",
                    fixed_size_chunking_configuration=bedrock.CfnDataSource.FixedSizeChunkingConfigurationProperty(
                        max_tokens=300, overlap_percentage=20
                    ),
                )
            ),
        )
        data_source.apply_removal_policy(RemovalPolicy.DESTROY)
        data_source.add_resource_dependency(kb)
        return kb, data_source, vector_index

    def _function(
        self, logical_id: str, function_name: str, package: str, *, memory: int, timeout: int, env: dict[str, str]
    ) -> lambda_.Function:
        directory, bundled = asset_dir(package)
        if not bundled:
            Annotations.of(self).add_warning_v2(
                f"btm:unbundled:{package}",
                f"{function_name}: dependencies not bundled. Run `python scripts/build_lambdas.py` before cdk deploy.",
            )
        log_group = logs.LogGroup(
            self,
            f"{logical_id}Logs",
            log_group_name=f"/aws/lambda/{function_name}",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        return lambda_.Function(
            self,
            logical_id,
            function_name=function_name,
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler=f"{package}.handler.handler",
            code=lambda_.Code.from_asset(str(directory)),
            memory_size=memory,
            timeout=Duration.seconds(timeout),
            tracing=lambda_.Tracing.ACTIVE,
            log_group=log_group,
            environment={
                "POWERTOOLS_SERVICE_NAME": function_name,
                "POWERTOOLS_METRICS_NAMESPACE": "BugTimeMachine",
                "POWERTOOLS_LOG_LEVEL": "INFO",
                "BTM_REGION": REGION,
                **env,
            },
        )
