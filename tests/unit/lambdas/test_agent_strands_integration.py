"""The real Strands Agent and BedrockModel, end to end, with only the Bedrock HTTP layer scripted.

The other agent tests replace ``build_agent`` with a fake. This one keeps everything real
(event loop, tool calling, our ``search_runbooks`` tool, structured output parsing,
post-validation) and swaps only ``converse_stream`` on the boto client, so a Strands
upgrade that changes the request or response shape fails here instead of silently
falling back to rules in production.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from shared.models import CrashSnapshot
from tests.conftest import snapshot_dict

RB001 = "s3://btm-kb-docs/runbooks/rb-001-decimal-money.md"

DIAGNOSIS = {
    "summary": "Coupon discount multiplies a Decimal by a float.",
    "root_cause": "apply_coupon multiplies the Decimal subtotal by a float coupon rate from COUPON_RATES.",
    "category": "TYPE_MISMATCH",
    "confidence": 0.86,
    "suspected_file": "demo_app/pricing.py",
    "suspected_function": "apply_coupon",
    "suspected_line": 37,
    "suggested_fix": "Convert the rate with Decimal(str(rate)) (RB-001).",
    "fix_edits": [
        {
            "file": "demo_app/pricing.py",
            "old": "    rate = COUPON_RATES[code]",
            "new": "    rate = Decimal(str(COUPON_RATES[code]))",
        }
    ],
    "matched_runbook_uri": RB001,
    "cited_s3_uris": [RB001],
    "runbook_ids": ["RB-001"],
    "replay_notes": "Replay POST /checkout with coupon NEWYEAR15.",
}


class Retriever:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def retrieve(self, **kwargs: Any) -> dict[str, Any]:
        self.queries.append(kwargs["retrievalQuery"]["text"])
        return {
            "retrievalResults": [
                {
                    "content": {"text": "# RB-001 Decimal money\nNever multiply Decimal by float."},
                    "location": {"s3Location": {"uri": RB001}},
                    "metadata": {"doc_id": "RB-001"},
                    "score": 0.71,
                }
            ]
        }


def _stream(blocks: list[dict[str, Any]], stop: str) -> dict[str, Any]:
    events: list[dict[str, Any]] = [{"messageStart": {"role": "assistant"}}]
    for index, block in enumerate(blocks):
        if "toolUse" in block:
            tool = block["toolUse"]
            events.append(
                {
                    "contentBlockStart": {
                        "contentBlockIndex": index,
                        "start": {"toolUse": {"toolUseId": tool["toolUseId"], "name": tool["name"]}},
                    }
                }
            )
            events.append(
                {"contentBlockDelta": {"contentBlockIndex": index, "delta": {"toolUse": {"input": tool["input"]}}}}
            )
        else:
            events.append({"contentBlockDelta": {"contentBlockIndex": index, "delta": {"text": block["text"]}}})
        events.append({"contentBlockStop": {"contentBlockIndex": index}})
    events.append({"messageStop": {"stopReason": stop}})
    events.append(
        {
            "metadata": {
                "usage": {"inputTokens": 1500, "outputTokens": 200, "totalTokens": 1700},
                "metrics": {"latencyMs": 5},
            }
        }
    )
    return {"stream": iter(events)}


class ScriptedBedrock:
    """Answers converse_stream like Claude would: search first, then the structured diagnosis.

    ``lazy`` models the case where the model first answers in prose instead of calling the
    output tool, which makes Strands escalate to a strict mechanism (forced tool or native
    output). ``reject_strict`` makes Bedrock refuse those strict requests with a message the
    SDK does not recognise.
    """

    def __init__(self, *, lazy: int = 0, reject_strict: bool = False) -> None:
        self.requests: list[dict[str, Any]] = []
        self.mechanisms: list[str] = []
        self.strict_requests = 0
        self.lazy = lazy
        self.reject_strict = reject_strict

    def __call__(self, **request: Any) -> dict[str, Any]:
        self.requests.append(request)
        choice = request.get("toolConfig", {}).get("toolChoice", {})
        strict = "outputConfig" in request or "tool" in choice or "any" in choice
        if strict:
            self.strict_requests += 1
            if self.reject_strict:
                from botocore.exceptions import ClientError

                error = {"Code": "ValidationException", "Message": "The provided request is not valid for this model"}
                raise ClientError({"Error": error}, "ConverseStream")
        messages = request["messages"]
        searched = any("toolResult" in block for m in messages for block in m.get("content", []))
        if not searched and not strict:
            query = json.dumps({"query": "TypeError Decimal float apply_coupon"})
            return _stream(
                [{"toolUse": {"toolUseId": "t-search", "name": "search_runbooks", "input": query}}], "tool_use"
            )
        if self.lazy and not strict:
            self.lazy -= 1
            return _stream([{"text": "It looks like a Decimal/float mix-up in apply_coupon."}], "end_turn")
        if "outputConfig" in request:
            self.mechanisms.append("native")
            return _stream([{"text": json.dumps(DIAGNOSIS)}], "end_turn")
        tools = [t["toolSpec"]["name"] for t in request.get("toolConfig", {}).get("tools", [])]
        output_tool = next(name for name in tools if name != "search_runbooks")
        self.mechanisms.append("forced" if strict else "auto")
        return _stream(
            [
                {
                    "toolUse": {
                        "toolUseId": f"t-out-{len(self.requests)}",
                        "name": output_tool,
                        "input": json.dumps(DIAGNOSIS),
                    }
                }
            ],
            "tool_use",
        )


def install(monkeypatch: pytest.MonkeyPatch, fake: ScriptedBedrock) -> ScriptedBedrock:
    from diagnose_agent import agent as agent_module

    real_build = agent_module.build_agent

    def build_agent(model_id: str, max_tokens: int, search_tool: Any, **kwargs: Any) -> Any:
        agent = real_build(model_id, max_tokens, search_tool, **kwargs)
        monkeypatch.setattr(agent.model.client, "converse_stream", fake)
        monkeypatch.setattr(agent.model.client, "converse", fake)
        return agent

    monkeypatch.setattr(agent_module, "build_agent", build_agent)
    return fake


@pytest.fixture
def scripted(monkeypatch: pytest.MonkeyPatch) -> ScriptedBedrock:
    return install(monkeypatch, ScriptedBedrock())


def test_real_strands_agent_runs_tool_and_returns_validated_diagnosis(scripted: ScriptedBedrock) -> None:
    from diagnose_agent.agent import run_agent

    retriever = Retriever()
    run = run_agent(
        CrashSnapshot.model_validate(snapshot_dict()),
        [],
        retriever=retriever,
        kb_id="KB123",
        model_id="global.anthropic.claude-sonnet-4-6",
        min_score=0.4,
        top_k=5,
        max_tokens=2048,
    )

    assert retriever.queries == ["TypeError Decimal float apply_coupon"]
    assert run.diagnosis.category.value == "TYPE_MISMATCH"
    assert [c.s3_uri for c in run.citations] == [RB001]
    assert run.citations[0].runbook_id == "RB-001"
    assert len(run.diagnosis.fix_edits) == 1
    assert run.usage is not None
    assert run.usage.input_tokens >= 1500

    first = scripted.requests[0]
    assert first["modelId"] == "global.anthropic.claude-sonnet-4-6"
    assert "untrusted_request" in first["messages"][0]["content"][0]["text"]
    assert any("Bug Time Machine" in block.get("text", "") for block in first["system"])
    tool_names = [t["toolSpec"]["name"] for t in first["toolConfig"]["tools"]]
    assert "search_runbooks" in tool_names
    assert scripted.mechanisms == ["auto"]


def test_real_bedrock_client_targets_mumbai(scripted: ScriptedBedrock) -> None:
    from diagnose_agent import agent as agent_module
    from diagnose_agent.agent import SearchLedger, make_search_tool

    tool = make_search_tool(Retriever(), "KB123", min_score=0.4, top_k=5, ledger=SearchLedger())
    agent = agent_module.build_agent("global.anthropic.claude-sonnet-4-6", 1024, tool)
    assert agent.model.client.meta.region_name == "ap-southeast-2"


def _run() -> Any:
    from diagnose_agent.agent import run_agent

    return run_agent(
        CrashSnapshot.model_validate(snapshot_dict()),
        [],
        retriever=Retriever(),
        kb_id="KB123",
        model_id="global.anthropic.claude-sonnet-4-6",
        min_score=0.4,
        top_k=5,
        max_tokens=2048,
    )


def test_prose_answer_is_escalated_to_structured_output(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install(monkeypatch, ScriptedBedrock(lazy=1))
    run = _run()
    assert fake.strict_requests >= 1, "Strands should escalate when the model answers in prose"
    assert fake.mechanisms[-1] in ("forced", "native")
    assert run.diagnosis.category.value == "TYPE_MISMATCH"


def test_rejected_strict_output_is_retried_with_auto(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = install(monkeypatch, ScriptedBedrock(lazy=1, reject_strict=True))
    run = _run()
    assert fake.strict_requests >= 1
    assert fake.mechanisms == ["auto"]
    assert [c.s3_uri for c in run.citations] == [RB001]


def test_model_that_never_produces_output_maps_to_agent_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from diagnose_agent.agent import DiagnosisAgentError

    install(monkeypatch, ScriptedBedrock(lazy=99, reject_strict=True))
    with pytest.raises(DiagnosisAgentError):
        _run()


def test_in_lambda_throttle_backoff_fits_well_inside_the_lambda_timeout() -> None:
    import re
    from pathlib import Path

    from diagnose_agent.agent import THROTTLE_RETRY

    stack = Path("infra/btm_infra/stack.py").read_text()
    match = re.search(r'"btm-diagnose-agent".*?timeout=(\d+)', stack, re.S)
    assert match, "diagnose Lambda timeout not found"
    lambda_timeout_s = int(match.group(1))

    waits = [
        min(THROTTLE_RETRY["initial_delay"] * 2**i, THROTTLE_RETRY["max_delay"])
        for i in range(THROTTLE_RETRY["max_attempts"] - 1)
    ]
    # Leave room for three model round trips (read_timeout 60 s is the hard cap per call; typical is far less).
    assert sum(waits) <= 10
    assert sum(waits) < lambda_timeout_s / 4


def test_throttling_inside_the_event_loop_surfaces_fast_as_bedrock_throttled(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from botocore.exceptions import ClientError

    from diagnose_agent.agent import BedrockThrottledError

    started = time.monotonic()

    class Throttled(ScriptedBedrock):
        def __call__(self, **request: Any) -> dict[str, Any]:
            self.requests.append(request)
            raise ClientError(
                {"Error": {"Code": "ThrottlingException", "Message": "Too many requests"}}, "ConverseStream"
            )

    fake = install(monkeypatch, Throttled())
    with pytest.raises(BedrockThrottledError):
        _run()
    assert len(fake.requests) <= 3
    assert time.monotonic() - started < 15, "throttling must surface in seconds, not minutes"


def test_daily_quota_is_not_retried_inside_the_lambda(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen live: a zero daily quota cost up to 25 s of retries per diagnosis in a fresh container."""
    import time

    from botocore.exceptions import ClientError

    from diagnose_agent import agent as agent_module
    from diagnose_agent.agent import BedrockThrottledError, DiagnosisAgentError

    monkeypatch.setattr(agent_module, "_skip_model_until", 0.0)
    started = time.monotonic()

    class DailyQuota(ScriptedBedrock):
        def __call__(self, **request: Any) -> dict[str, Any]:
            self.requests.append(request)
            raise ClientError(
                {"Error": {"Code": "ThrottlingException", "Message": "Too many tokens per day, please wait"}},
                "ConverseStream",
            )

    fake = install(monkeypatch, DailyQuota())
    with pytest.raises(DiagnosisAgentError) as raised:
        _run()
    assert not isinstance(raised.value, BedrockThrottledError)
    assert len(fake.requests) == 1, "no retries for a daily quota"
    assert time.monotonic() - started < 5
    monkeypatch.setattr(agent_module, "_skip_model_until", 0.0)


def test_tool_loop_is_capped_by_turn_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A model that never stops searching costs at most AGENT_LIMITS['turns'] model calls."""
    from diagnose_agent.agent import AGENT_LIMITS, DiagnosisAgentError

    class Obsessive(ScriptedBedrock):
        def __call__(self, **request: Any) -> dict[str, Any]:
            self.requests.append(request)
            query = json.dumps({"query": f"search {len(self.requests)}"})
            return _stream(
                [{"toolUse": {"toolUseId": f"t{len(self.requests)}", "name": "search_runbooks", "input": query}}],
                "tool_use",
            )

    fake = install(monkeypatch, Obsessive())
    with pytest.raises(DiagnosisAgentError) as err:
        _run()
    assert len(fake.requests) <= AGENT_LIMITS["turns"]
    assert "limit_turns" in str(err.value)


def test_invalid_structured_output_is_not_retried_forever(monkeypatch: pytest.MonkeyPatch) -> None:
    from diagnose_agent.agent import AGENT_LIMITS, DiagnosisAgentError

    class Sloppy(ScriptedBedrock):
        def __call__(self, **request: Any) -> dict[str, Any]:
            self.requests.append(request)
            tools = [t["toolSpec"]["name"] for t in request.get("toolConfig", {}).get("tools", [])]
            output_tool = next(name for name in tools if name != "search_runbooks")
            bad = json.dumps({"summary": "too short"})
            return _stream(
                [{"toolUse": {"toolUseId": f"t{len(self.requests)}", "name": output_tool, "input": bad}}], "tool_use"
            )

    fake = install(monkeypatch, Sloppy())
    with pytest.raises(DiagnosisAgentError):
        _run()
    assert len(fake.requests) <= AGENT_LIMITS["turns"]
