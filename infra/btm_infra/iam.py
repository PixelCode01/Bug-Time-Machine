from __future__ import annotations

import os

from aws_cdk import Aws
from aws_cdk import aws_iam as iam

# Kept in step with shared.constants.DEFAULT_REGION (a test checks it); override with BTM_REGION.
DEFAULT_REGION = "ap-southeast-2"
REGION = os.environ.get("BTM_REGION") or DEFAULT_REGION
# Inference profiles that route across regions: global, or within a geography.
CROSS_REGION_PREFIXES = ("global.", "apac.", "au.", "in.", "jp.", "us.", "eu.")


def model_invoke_statement(model_id: str, base_model_id: str) -> iam.PolicyStatement:
    """InvokeModel rights for a model or a cross-region inference profile.

    Profiles route to foundation models in other regions, so they need the
    region-wildcard (and, for global profiles, region-less) model ARNs. These are
    the only ARNs in the stack that do not name the deployment region.
    """
    actions = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
    if model_id.startswith(CROSS_REGION_PREFIXES):
        resources = [
            f"arn:aws:bedrock:{REGION}:{Aws.ACCOUNT_ID}:inference-profile/{model_id}",
            f"arn:aws:bedrock:*::foundation-model/{base_model_id}*",
            f"arn:aws:bedrock:::foundation-model/{base_model_id}*",
        ]
    else:
        resources = [f"arn:aws:bedrock:{REGION}::foundation-model/{model_id}"]
    return iam.PolicyStatement(sid="InvokeDiagnosisModel", actions=actions, resources=resources)
