"""Small live checks for BTM. Sends no customer data and makes no configuration changes."""

from __future__ import annotations

import json
from typing import Any

import boto3
from botocore.config import Config

from btm_aws import ACCEPTABLE_DOCS, CALIBRATION_QUERIES, TITAN, default_profile, load_outputs
from shared.constants import REGION


def checks(runtime: Any, retrieval: Any, model: str, kb: str) -> dict[str, str]:
    status = {}
    try:
        response = runtime.converse(
            modelId=model,
            messages=[{"role": "user", "content": [{"text": "Reply with exactly OK"}]}],
            inferenceConfig={"maxTokens": 8, "temperature": 0},
        )
        text = response["output"]["message"]["content"][0]["text"]
        status["diagnosis_model"] = "ready" if text.strip().upper().rstrip(".") == "OK" else "unexpected response"
    except Exception as err:
        status["diagnosis_model"] = type(err).__name__
    try:
        result = runtime.invoke_model(
            modelId=TITAN, body=json.dumps({"inputText": "synthetic checkout discount"}), contentType="application/json"
        )
        vector = json.loads(result["body"].read())["embedding"]
        status["embeddings"] = "ready" if isinstance(vector, list) and len(vector) > 0 else "empty embedding"
    except Exception as err:
        status["embeddings"] = type(err).__name__
    try:
        hits = retrieval.retrieve(
            knowledgeBaseId=kb,
            retrievalQuery={"text": CALIBRATION_QUERIES["RB-001"]},
            retrievalConfiguration={"vectorSearchConfiguration": {"numberOfResults": 3}},
        )["retrievalResults"]
        found = any(hit.get("metadata", {}).get("doc_id") in ACCEPTABLE_DOCS["RB-001"] for hit in hits)
        status["checkout_runbook"] = "ready" if found else "no matching runbook"
    except Exception as err:
        status["checkout_runbook"] = type(err).__name__
    return status


def recommendation(status: dict[str, str]) -> str:
    model = status["diagnosis_model"] == "ready"
    embeddings = status["embeddings"] == "ready"
    if embeddings and status["checkout_runbook"] != "ready":
        return "Run the seed step and retest retrieval. Verify diagnosis separately."
    if not model:
        return "Keep rule-based diagnosis. No model-generated diagnosis verified."
    if not embeddings:
        return "Test an agent diagnosis without citations. Keep the rules fallback."
    return "Run the end-to-end evaluation. Confirm fresh agent output and citations before recording."


def main() -> int:
    outputs = load_outputs()
    session = boto3.Session(profile_name=default_profile(), region_name=REGION)
    cfg = Config(retries={"max_attempts": 0}, read_timeout=25, connect_timeout=8)
    model = session.client("lambda", config=cfg).get_function_configuration(
        FunctionName=outputs["DiagnoseAgentFnName"]
    )["Environment"]["Variables"]["BTM_MODEL_ID"]
    result = checks(
        session.client("bedrock-runtime", config=cfg),
        session.client("bedrock-agent-runtime", config=cfg),
        model,
        outputs["KnowledgeBaseId"],
    )
    print(json.dumps({"region": REGION, "model": model, **result}, indent=2))
    print(recommendation(result))
    return int(any(value != "ready" for value in result.values()))


if __name__ == "__main__":
    raise SystemExit(main())
