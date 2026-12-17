"""Offline proxy for Knowledge Base retrieval: plain TF-IDF over runbook chunks.

Titan embeddings are not available offline, but if a lexical ranker cannot put the right
runbook first for a planted crash, embeddings are unlikely to either. This keeps runbook
edits from silently dropping the phrases each crash will be searched with.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path

import pytest

from shared.ids import innermost_app_frame
from shared.models import CrashSnapshot
from tests.conftest import REPO, snapshot_dict

RUNBOOKS = REPO / "runbooks"
CHUNK_WORDS = 220  # close to the KB's 300-token fixed-size chunks
TOKEN = re.compile(r"[a-z0-9_]+")


def tokens(text: str) -> list[str]:
    return [t for t in TOKEN.findall(text.lower()) if len(t) > 1]


def chunks() -> list[tuple[str, list[str]]]:
    out: list[tuple[str, list[str]]] = []
    for path in sorted(RUNBOOKS.glob("*.md")):
        words = tokens(path.read_text(encoding="utf-8"))
        for start in range(0, len(words), CHUNK_WORDS * 4 // 5):  # 20 % overlap, like the data source
            out.append((path.stem, words[start : start + CHUNK_WORDS]))
    return out


def rank(query: str) -> list[tuple[str, float]]:
    corpus = chunks()
    df = Counter(t for _, words in corpus for t in set(words))
    n = len(corpus)
    q = Counter(tokens(query))
    best: dict[str, float] = {}
    for doc, words in corpus:
        tf = Counter(words)
        score = sum(q[t] * (1 + math.log(tf[t])) * math.log(1 + n / df[t]) for t in q if tf[t])
        best[doc] = max(best.get(doc, 0.0), score)
    return sorted(best.items(), key=lambda kv: kv[1], reverse=True)


def agent_query(scenario: str) -> str:
    """What the system prompt tells the agent to search with: type, message, innermost in-app function."""
    snapshot = CrashSnapshot.model_validate(snapshot_dict(scenario))
    frame = innermost_app_frame(snapshot.exception.frames)
    function = frame.function if frame else ""
    return f"{snapshot.exception.type} {snapshot.exception.message} {function}"


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("checkout-gst-decimal", {"rb-001-money-decimal-arithmetic", "pm-2025-031-diwali-coupon-typeerror"}),
        ("payment-webhook-unsigned-ping", {"rb-002-payment-webhook-signatures", "pm-2025-044-webhook-ping-keyerror"}),
        ("refund-rupee-string", {"rb-003-refund-amount-parsing"}),
    ],
)
def test_right_runbook_ranks_first_for_each_planted_crash(scenario: str, expected: set[str]) -> None:
    ranking = rank(agent_query(scenario))
    top, top_score = ranking[0]
    assert top in expected, ranking[:3]
    runner_up = next(score for doc, score in ranking if doc not in expected)
    assert top_score > 1.2 * runner_up, f"{scenario}: weak margin {ranking[:4]}"


def test_pii_runbook_is_not_a_catch_all() -> None:
    """RB-004 (PII handling) must not outrank the bug runbooks on crash queries."""
    for scenario in ("checkout-gst-decimal", "payment-webhook-unsigned-ping", "refund-rupee-string"):
        assert rank(agent_query(scenario))[0][0] != "rb-004-pii-handling-and-redaction"


def test_every_runbook_has_metadata_with_its_id() -> None:
    import json

    for path in sorted(RUNBOOKS.glob("*.md")):
        sidecar = Path(f"{path}.metadata.json")
        assert sidecar.exists(), path.name
        doc_id = json.loads(sidecar.read_text())["metadataAttributes"]["doc_id"]
        assert doc_id.lower() in path.stem, (doc_id, path.name)
