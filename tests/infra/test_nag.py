from __future__ import annotations

import aws_cdk as cdk
from aws_cdk.assertions import Annotations, Match
from cdk_nag import AwsSolutionsChecks

from btm_infra.stack import BtmStack


def test_stack_passes_aws_solutions_checks_with_justified_suppressions() -> None:
    app = cdk.App(
        context={
            "btmModelId": "global.anthropic.claude-sonnet-4-6",
            "btmModelBaseId": "anthropic.claude-sonnet-4-6",
        }
    )
    stack = BtmStack(app, "BtmStack", env=cdk.Environment(account="111111111111", region="ap-southeast-2"))
    cdk.Aspects.of(app).add(AwsSolutionsChecks())
    annotations = Annotations.from_stack(stack)
    errors = annotations.find_error("*", Match.string_like_regexp("AwsSolutions-.*"))
    warnings = annotations.find_warning("*", Match.string_like_regexp("AwsSolutions-.*"))
    assert [str(e.entry.data) for e in errors] == []
    assert [str(w.entry.data) for w in warnings] == []
