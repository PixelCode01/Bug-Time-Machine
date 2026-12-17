"""CloudWatch dashboard and alarms for the crash pipeline.

Every custom metric is emitted by Powertools with the default ``service``
dimension, which the stack sets to the Lambda function name.
"""

from __future__ import annotations

from aws_cdk import Duration
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subs
from aws_cdk import aws_stepfunctions as sfn
from constructs import Construct

NAMESPACE = "BugTimeMachine"
DASHBOARD_NAME = "BugTimeMachine"
PERIOD = Duration.minutes(5)


def custom_metric(name: str, service: str, statistic: str = "Sum") -> cw.Metric:
    return cw.Metric(
        namespace=NAMESPACE,
        metric_name=name,
        dimensions_map={"service": service},
        statistic=statistic,
        period=PERIOD,
        label=name,
    )


class Observability(Construct):
    """Dashboard plus alarms. Alarms notify an SNS topic only when an email is given."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        ingest_fn: lambda_.IFunction,
        verify_fn: lambda_.IFunction,
        diagnose_fn: lambda_.IFunction,
        postmortem_fn: lambda_.IFunction,
        pipeline: sfn.IStateMachine,
        alarm_email: str | None = None,
    ) -> None:
        super().__init__(scope, construct_id)
        ingest = ingest_fn.function_name
        verify = verify_fn.function_name
        diagnose = diagnose_fn.function_name
        postmortem = postmortem_fn.function_name

        agent = custom_metric("DiagnosisAgent", diagnose)
        fallback = custom_metric("DiagnosisFallbackRules", diagnose)
        # Crashes are sparse, so 5-minute periods rarely hold enough diagnoses for an M-of-N alarm (seen live:
        # 100% fallback all day, alarm still OK). Judge one hour at a time, once it has at least 2 diagnoses.
        hourly_agent = custom_metric("DiagnosisAgent", diagnose).with_(period=Duration.hours(1))
        hourly_fallback = custom_metric("DiagnosisFallbackRules", diagnose).with_(period=Duration.hours(1))
        hourly_fallback_rate = cw.MathExpression(
            expression="IF(agent + fallback >= 2, 100 * fallback / (agent + fallback), 0)",
            using_metrics={"agent": hourly_agent, "fallback": hourly_fallback},
            label="Fallback rate % (1 h, at least 2 diagnoses)",
            period=Duration.hours(1),
        )

        functions = [ingest_fn, verify_fn, diagnose_fn, postmortem_fn]
        strict_functions = [ingest_fn, verify_fn, postmortem_fn]
        self.dashboard = cw.Dashboard(
            self,
            "Dashboard",
            dashboard_name=DASHBOARD_NAME,
            default_interval=Duration.hours(3),
        )
        self.dashboard.add_widgets(
            cw.TextWidget(
                markdown=(
                    "# Bug Time Machine\n"
                    "Crash → scrub → independent PII check → agent diagnosis → replay-verified fix → post-mortem. "
                    "**PiiBlocked > 0 means layer 2 caught something layer 1 missed.**"
                ),
                width=24,
                height=2,
            )
        )
        self.dashboard.add_widgets(
            cw.GraphWidget(
                title="Crash funnel",
                left=[
                    custom_metric("CrashIngested", ingest),
                    custom_metric("PiiClean", verify),
                    custom_metric("PiiBlocked", verify),
                    custom_metric("CrashResolved", ingest),
                ],
                # Totals over the selected range: crashes arrive in bursts, and lines between sparse
                # datapoints read as trends that never happened.
                view=cw.GraphWidgetView.BAR,
                set_period_to_time_range=True,
                width=8,
            ),
            cw.GraphWidget(
                title="Diagnosis source",
                left=[agent, fallback, custom_metric("DiagnosisReused", diagnose)],
                view=cw.GraphWidgetView.BAR,
                set_period_to_time_range=True,
                width=8,
            ),
            cw.GraphWidget(
                title="Agent guardrails",
                left=[
                    custom_metric("DiagnosisRedacted", diagnose),
                    custom_metric("FixEditDropped", diagnose),
                    custom_metric("FixEditFromRules", diagnose),
                    custom_metric("RetrievalThrottled", diagnose),
                    custom_metric("PostMortemSkippedPii", postmortem),
                ],
                width=8,
            ),
        )
        self.dashboard.add_widgets(
            cw.GraphWidget(
                title="Lambda errors",
                left=[fn.metric_errors(period=PERIOD, label=fn_name) for fn, fn_name in _named(functions)],
                width=8,
            ),
            cw.GraphWidget(
                title="p95 latency (ms): Lambdas and API",
                left=[
                    *(
                        fn.metric_duration(period=PERIOD, statistic="p95", label=fn_name)
                        for fn, fn_name in _named(functions)
                    ),
                    custom_metric("ApiLatency", ingest, statistic="p95"),
                ],
                width=8,
            ),
            cw.GraphWidget(
                title="Pipeline executions",
                left=[
                    pipeline.metric_started(period=PERIOD),
                    pipeline.metric_succeeded(period=PERIOD),
                    pipeline.metric_failed(period=PERIOD),
                    pipeline.metric_timed_out(period=PERIOD),
                ],
                view=cw.GraphWidgetView.BAR,
                set_period_to_time_range=True,
                width=8,
            ),
        )
        ttr = [
            cw.Metric(
                namespace=NAMESPACE,
                metric_name="TimeToResolve",
                dimensions_map={"service": ingest},
                statistic=stat,
                period=Duration.days(1),
                label=f"{label} crash → verified fix (s)",
            )
            for stat, label in (("Average", "Mean"), ("Minimum", "Fastest"), ("SampleCount", "Fixes:"))
        ]
        self.dashboard.add_widgets(
            cw.SingleValueWidget(title="Time to resolve (24 h)", metrics=ttr, width=24, height=3)
        )

        topic: sns.Topic | None = None
        if alarm_email:
            topic = sns.Topic(self, "AlarmTopic", display_name="Bug Time Machine alarms")
            topic.add_subscription(subs.EmailSubscription(alarm_email))

        self.alarms: list[cw.Alarm] = [
            cw.Alarm(
                self,
                "PiiBlockedAlarm",
                alarm_name="btm-pii-blocked",
                alarm_description="Layer-2 detector blocked a snapshot: the scrubber missed a PII pattern.",
                metric=custom_metric("PiiBlocked", verify),
                threshold=1,
                evaluation_periods=1,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ),
            cw.Alarm(
                self,
                "PipelineFailedAlarm",
                alarm_name="btm-pipeline-failed",
                alarm_description="A crash pipeline execution failed or timed out.",
                metric=cw.MathExpression(
                    expression="failed + timedout",
                    using_metrics={
                        "failed": pipeline.metric_failed(period=PERIOD),
                        "timedout": pipeline.metric_timed_out(period=PERIOD),
                    },
                    period=PERIOD,
                ),
                threshold=1,
                evaluation_periods=1,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ),
            cw.Alarm(
                self,
                "FallbackRateAlarm",
                alarm_name="btm-agent-fallback-high",
                alarm_description="Over half of diagnoses fell back to rules: check Bedrock model access or quotas.",
                metric=hourly_fallback_rate,
                threshold=50,
                evaluation_periods=1,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_THRESHOLD,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ),
            cw.Alarm(
                self,
                "LambdaErrorsAlarm",
                alarm_name="btm-lambda-errors",
                # The diagnose Lambda raises DiagnosisAgentError/BedrockThrottledError on purpose so
                # the state machine routes to the fallback; those are covered by the fallback-rate
                # alarm. Counting them here kept this alarm red through a whole Bedrock outage (seen live).
                alarm_description="An ingest, verify-pii or sync-postmortem Lambda raised an unhandled error.",
                metric=cw.MathExpression(
                    expression="SUM([" + ",".join(f"e{i}" for i in range(len(strict_functions))) + "])",
                    using_metrics={f"e{i}": fn.metric_errors(period=PERIOD) for i, fn in enumerate(strict_functions)},
                    period=PERIOD,
                ),
                threshold=1,
                evaluation_periods=1,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ),
        ]
        if topic is not None:
            for alarm in self.alarms:
                alarm.add_alarm_action(cw_actions.SnsAction(topic))

        self.dashboard.add_widgets(cw.AlarmStatusWidget(title="Alarms", alarms=list(self.alarms), width=24, height=3))


def _named(functions: list[lambda_.IFunction]) -> list[tuple[lambda_.IFunction, str]]:
    labels = ["ingest", "verify-pii", "diagnose-agent", "sync-postmortem"]
    return list(zip(functions, labels, strict=True))
