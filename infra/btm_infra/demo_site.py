"""BtmDemoSite: the dashboard's recorded demo, public on CloudFront, so anyone can try BTM from a link.

It serves the static `dashboard/` folder only. With no API configured, the page replays `demo/data.json`
in the browser; it holds no token and cannot reach the BTM API. Deploy with
`python scripts/btm_aws.py demo-site`; it is independent of BtmStack.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from aws_cdk import CfnOutput, RemovalPolicy, Stack
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_deployment as s3deploy
from cdk_nag import NagPackSuppression, NagSuppressions
from constructs import Construct

DASHBOARD_DIR = Path(__file__).resolve().parents[2] / "dashboard"


class BtmDemoSite(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs: Any) -> None:
        super().__init__(scope, construct_id, **kwargs)
        bucket = s3.Bucket(
            self,
            "SiteBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )
        distribution = cloudfront.Distribution(
            self,
            "Site",
            comment="Bug Time Machine recorded demo",
            default_root_object="index.html",
            price_class=cloudfront.PriceClass.PRICE_CLASS_200,  # includes edge locations in India
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
                response_headers_policy=cloudfront.ResponseHeadersPolicy.SECURITY_HEADERS,
            ),
        )
        s3deploy.BucketDeployment(
            self,
            "Dashboard",
            sources=[s3deploy.Source.asset(str(DASHBOARD_DIR))],
            destination_bucket=bucket,
            distribution=distribution,
            distribution_paths=["/*"],
        )
        CfnOutput(self, "DemoUrl", value=f"https://{distribution.distribution_domain_name}/")
        NagSuppressions.add_stack_suppressions(
            self,
            [
                NagPackSuppression(
                    id="AwsSolutions-S1",
                    reason="Static demo files only, read through CloudFront; no user data is stored here.",
                ),
                NagPackSuppression(
                    id="AwsSolutions-CFR1", reason="A public demo for judges anywhere; no geo restriction."
                ),
                NagPackSuppression(
                    id="AwsSolutions-CFR2", reason="Static, read-only files with no backend behind them."
                ),
                NagPackSuppression(id="AwsSolutions-CFR3", reason="A demo page; no access log is needed."),
                NagPackSuppression(
                    id="AwsSolutions-CFR4",
                    reason="Uses the default *.cloudfront.net certificate, which fixes the TLS policy.",
                ),
                NagPackSuppression(
                    id="AwsSolutions-IAM4",
                    reason="CDK's BucketDeployment and auto-delete helpers use AWSLambdaBasicExecutionRole.",
                ),
                NagPackSuppression(
                    id="AwsSolutions-IAM5",
                    reason="CDK's BucketDeployment helper copies the asset into this bucket (prefix wildcards).",
                ),
                NagPackSuppression(
                    id="AwsSolutions-L1", reason="CDK-managed helper Lambdas; their runtime is set by CDK."
                ),
            ],
        )
