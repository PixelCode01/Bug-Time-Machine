from __future__ import annotations

import aws_cdk as cdk
from aws_cdk.assertions import Annotations, Match, Template
from cdk_nag import AwsSolutionsChecks

from btm_infra.demo_site import BtmDemoSite


def _stack() -> tuple[cdk.App, BtmDemoSite]:
    app = cdk.App()
    return app, BtmDemoSite(app, "BtmDemoSite", env=cdk.Environment(account="111111111111", region="ap-southeast-2"))


def test_demo_site_is_private_s3_behind_cloudfront_https() -> None:
    _, stack = _stack()
    template = Template.from_stack(stack)
    template.has_resource_properties(
        "AWS::S3::Bucket",
        {
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            }
        },
    )
    template.resource_count_is("AWS::CloudFront::OriginAccessControl", 1)
    template.has_resource_properties(
        "AWS::CloudFront::Distribution",
        {
            "DistributionConfig": Match.object_like(
                {
                    "DefaultRootObject": "index.html",
                    "DefaultCacheBehavior": Match.object_like({"ViewerProtocolPolicy": "redirect-to-https"}),
                }
            )
        },
    )
    # The demo site holds no secrets and calls nothing: no API URL, token or Lambda of BtmStack in it.
    rendered = str(template.to_json())
    assert "btm/api-token" not in rendered
    assert "execute-api" not in rendered


def test_demo_site_passes_aws_solutions_checks() -> None:
    app, stack = _stack()
    cdk.Aspects.of(app).add(AwsSolutionsChecks())
    annotations = Annotations.from_stack(stack)
    errors = annotations.find_error("*", Match.string_like_regexp("AwsSolutions-.*"))
    assert [str(e.entry.data) for e in errors] == []
