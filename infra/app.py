#!/usr/bin/env python3
"""CDK entry point. One region (BTM_REGION, default ap-southeast-2); the account comes from the environment."""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import aws_cdk as cdk
from cdk_nag import AwsSolutionsChecks

from btm_infra.demo_site import BtmDemoSite
from btm_infra.iam import REGION
from btm_infra.stack import BtmStack

app = cdk.App()
BtmStack(
    app,
    "BtmStack",
    env=cdk.Environment(account=os.environ["CDK_DEFAULT_ACCOUNT"], region=REGION),
    description="Bug Time Machine: scrubbed crash capture, Bedrock KB diagnosis and replay",
)
BtmDemoSite(
    app,
    "BtmDemoSite",
    env=cdk.Environment(account=os.environ["CDK_DEFAULT_ACCOUNT"], region=REGION),
    description="Bug Time Machine: the dashboard's recorded demo on CloudFront",
)
# Unsuppressed AwsSolutions findings fail synth; justifications live in btm_infra/nag.py.
cdk.Aspects.of(app).add(AwsSolutionsChecks())
app.synth()
