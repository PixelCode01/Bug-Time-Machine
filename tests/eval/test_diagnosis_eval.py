"""Live diagnosis eval (marker `aws`): real Bedrock model + Knowledge Base, about $0.30 a run.

Run after `scripts/btm_aws.py all` (uses the model and relevance floor it chose):
    make eval        # = pytest -m aws tests/eval -s ; table saved to .btm/eval-report.md
"""

from __future__ import annotations

import copy
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import boto3
import pytest
from rich.console import Console
from rich.table import Table

from diagnose_agent.agent import run_agent
from shared.ids import fingerprint
from shared.models import CrashSnapshot, Frame
from tests.conftest import REPO, snapshot_dict

pytestmark = pytest.mark.aws


@dataclass(frozen=True)
class Case:
    case_id: str
    snapshot: dict[str, Any]
    category: str | tuple[str, ...]
    file: str
    citations: tuple[str, ...]
    max_confidence: float | None = None


def _variant(name: str, mutate: Any) -> dict[str, Any]:
    data = copy.deepcopy(snapshot_dict(name))
    mutate(data)
    snapshot = CrashSnapshot.model_validate(data)
    data["fingerprint"] = fingerprint(snapshot.exception.type, snapshot.exception.frames)
    return data


def _winter10(data: dict[str, Any]) -> None:
    data["request"]["body"]["coupon_code"] = "WINTER10"
    data["request"]["body"]["items"] = [{"sku": "TSHIRT-BLK-M", "qty": 2}, {"sku": "MUG-STEEL", "qty": 1}]


def _rs_amount(data: dict[str, Any]) -> None:
    data["request"]["body"]["amount"] = "Rs. 2,499.00"


def _zero_division(data: dict[str, Any]) -> None:
    frame = Frame(
        file="demo_app/reviews.py",
        line=14,
        function="average_rating",
        code="    return sum(ratings) / len(ratings)",
        in_app=True,
        context_before=["def average_rating(ratings: list[int]) -> float:"],
        context_after=[],
    ).model_dump()
    data["exception"].update(
        type="ZeroDivisionError",
        message="division by zero",
        frames=[frame],
        traceback_text="ZeroDivisionError: division by zero",
    )
    data["request"].update(
        method="GET",
        path="/products/TSHIRT-BLK-M/rating",
        route_template="/products/{sku}/rating",
        body=None,
        body_encoding="none",
    )


CASES = [
    # A citation is correct when it is the runbook or the post-mortem for the same bug class.
    Case(
        "E1",
        _variant("checkout-gst-decimal", _winter10),
        "TYPE_MISMATCH",
        "demo_app/pricing.py",
        ("RB-001", "PM-2025-031"),
    ),
    Case(
        "E2",
        snapshot_dict("payment-webhook-unsigned-ping"),
        "MISSING_KEY",
        "demo_app/webhooks.py",
        ("RB-002", "PM-2025-044"),
    ),
    Case("E3", snapshot_dict("refund-rupee-string"), "INPUT_PARSING", "demo_app/refunds.py", ("RB-003",)),
    Case(
        "E4", snapshot_dict("checkout-gst-decimal"), "TYPE_MISMATCH", "demo_app/pricing.py", ("RB-001", "PM-2025-031")
    ),
    Case("E5", _variant("refund-rupee-string", _rs_amount), "INPUT_PARSING", "demo_app/refunds.py", ("RB-003",)),
    Case(
        "E6",
        _variant("checkout-gst-decimal", _zero_division),
        ("UNKNOWN", "TYPE_MISMATCH"),
        "demo_app/reviews.py",
        (),
        max_confidence=0.4,
    ),
]


def deployed_config(root: Path) -> dict[str, Any] | None:
    """The configuration that is actually deployed: what `btm_aws.py` chose and saved, not cdk.json defaults."""
    outputs_file = root / "cdk-outputs.json"
    if not outputs_file.exists():
        return None
    outputs = json.loads(outputs_file.read_text())["BtmStack"]
    state_file = root / ".btm" / "aws-state.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    context = json.loads((root / "cdk.json").read_text())["context"]
    model_id = os.environ.get("BTM_MODEL_ID") or state.get("model_id") or context["btmModelId"]
    floor = os.environ.get("BTM_KB_MIN_SCORE") or state.get("kb_min_score") or context.get("btmKbMinScore", 0.40)
    return {"kb_id": outputs["KnowledgeBaseId"], "model_id": model_id, "min_score": float(floor)}


@pytest.fixture(scope="module")
def live() -> dict[str, Any]:
    config = deployed_config(REPO)
    if config is None:
        pytest.skip("deploy first: cdk-outputs.json not found")
    return config


def _run_with_backoff(case: Case, live: dict[str, Any], retriever: Any) -> Any:
    from diagnose_agent.agent import BedrockThrottledError

    for attempt in range(3):
        try:
            return run_agent(
                CrashSnapshot.model_validate(case.snapshot),
                [],
                retriever=retriever,
                kb_id=live["kb_id"],
                model_id=live["model_id"],
                min_score=live["min_score"],
                top_k=5,
                max_tokens=2048,
            )
        except BedrockThrottledError:
            if attempt == 2:
                raise
            time.sleep(15 * (attempt + 1))
    raise AssertionError("unreachable")


def test_diagnosis_eval(live: dict[str, str]) -> None:
    retriever = boto3.client("bedrock-agent-runtime", region_name="ap-southeast-2")
    table = Table(title=f"Diagnosis eval · {live['model_id']} · floor {live['min_score']:.2f}")
    for column in ("id", "category", "file", "citation", "confidence", "edit", "latency ms", "tokens in/out"):
        table.add_column(column)
    correct = 0
    e6_ok = False
    rows: list[str] = []
    for case in CASES:
        started = time.perf_counter()
        run = _run_with_backoff(case, live, retriever)
        latency = int((time.perf_counter() - started) * 1000)
        d = run.diagnosis
        expected = case.category if isinstance(case.category, tuple) else (case.category,)
        category_ok = d.category.value in expected
        file_ok = d.suspected_file == case.file
        top = run.citations[0].runbook_id if run.citations else None
        citation_ok = top in case.citations if case.citations else True
        conf_ok = case.max_confidence is None or d.confidence <= case.max_confidence
        if case.case_id == "E6":
            e6_ok = conf_ok and file_ok
        if category_ok and file_ok and citation_ok and conf_ok:
            correct += 1
        usage = f"{run.usage.input_tokens}/{run.usage.output_tokens}" if run.usage else "—"
        mark = {True: "✓", False: "✗"}
        cells = [
            case.case_id,
            mark[category_ok],
            mark[file_ok],
            f"{mark[citation_ok]} {top or '—'}",
            f"{d.confidence:.2f}",
            "✓" if d.fix_edits else "—",
            str(latency),
            usage,
        ]
        table.add_row(*cells)
        rows.append("| " + " | ".join(cells) + " |")
    Console().print(table)
    markdown = [
        f"Diagnosis eval · model `{live['model_id']}` · relevance floor {live['min_score']:.2f} · "
        f"**{correct}/6 fully correct**",
        "",
        "| id | category | file | top citation | confidence | edit | latency ms | tokens in/out |",
        "|---|---|---|---|---|---|---|---|",
        *rows,
    ]
    report = REPO / ".btm" / "eval-report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("\n".join(markdown) + "\n")
    print(f"saved {report.relative_to(REPO)}")
    assert e6_ok, "E6 (no runbook covers it) must stay at confidence <= 0.4"
    assert correct >= 5, f"{correct}/6 cases fully correct"
