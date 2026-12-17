from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.eval.test_diagnosis_eval import deployed_config


def write(root: Path, *, state: dict[str, object] | None = None) -> None:
    (root / "cdk-outputs.json").write_text(json.dumps({"BtmStack": {"KnowledgeBaseId": "KB1"}}))
    (root / "cdk.json").write_text(json.dumps({"context": {"btmModelId": "from-cdk-json", "btmKbMinScore": 0.4}}))
    if state is not None:
        (root / ".btm").mkdir()
        (root / ".btm" / "aws-state.json").write_text(json.dumps(state))


def test_eval_uses_what_the_operator_deployed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BTM_MODEL_ID", raising=False)
    monkeypatch.delenv("BTM_KB_MIN_SCORE", raising=False)
    assert deployed_config(tmp_path) is None
    write(tmp_path, state={"model_id": "apac.chosen-by-preflight", "kb_min_score": 0.35})
    assert deployed_config(tmp_path) == {"kb_id": "KB1", "model_id": "apac.chosen-by-preflight", "min_score": 0.35}
    monkeypatch.setenv("BTM_MODEL_ID", "override")
    assert deployed_config(tmp_path)["model_id"] == "override"  # type: ignore[index]


def test_eval_falls_back_to_cdk_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BTM_MODEL_ID", raising=False)
    monkeypatch.delenv("BTM_KB_MIN_SCORE", raising=False)
    write(tmp_path)
    assert deployed_config(tmp_path) == {"kb_id": "KB1", "model_id": "from-cdk-json", "min_score": 0.4}
