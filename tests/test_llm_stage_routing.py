"""LLMClient picks the model for the current pipeline stage (models.by_stage)."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from typing import Any

import pytest

from berb.llm.client import LLMClient, LLMConfig
from berb.llm.cost_tracker import stage_attribution
from berb.llm.registry import RERANK_MODEL, TASK_PROFILES, ModelsConfig
from berb.llm.rerank import rerank
from berb.llm.vision import image_message
from berb.pipeline.stages import Stage


def _client(by_stage: bool = True, **models: str) -> LLMClient:
    llm = SimpleNamespace(
        provider="openrouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="k",
        api_key_env="",
        primary_model="openai/gpt-4o",
        fallback_models=(),
    )
    cfg = SimpleNamespace(llm=llm, models=ModelsConfig(by_stage=by_stage, **models))
    return LLMClient.from_rc_config(cfg)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Bodies of every request, answered without a network."""
    bodies: list[dict[str, Any]] = []

    def fake_urlopen(req: Any, timeout: float = 0) -> io.BytesIO:
        body = json.loads(req.data)
        bodies.append(body)
        if req.full_url.endswith("/rerank"):
            n = len(body["documents"])
            answer: dict[str, Any] = {"results": [{"index": i} for i in reversed(range(n))]}
        else:
            answer = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
        return io.BytesIO(json.dumps(answer).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    return bodies


_ASK = [{"role": "user", "content": "hi"}]


def test_each_stage_uses_its_task_model_and_effort(sent: list[dict[str, Any]]) -> None:
    client = _client()
    with stage_attribution(int(Stage.CODE_GENERATION)):
        client.chat(_ASK, max_tokens=1000)
    with stage_attribution(int(Stage.KNOWLEDGE_EXTRACT)):
        client.chat(_ASK, max_tokens=1000)
    client.chat(_ASK, max_tokens=1000)  # outside a stage

    code, fast, other = sent
    assert code["model"] == TASK_PROFILES["code"].primary
    assert code["reasoning"] == {"effort": "high"}
    # Reasoning counts against max_tokens, so the answer keeps its own 1000.
    assert code["max_tokens"] == 33_000
    assert fast["reasoning"] == {"effort": "none"}
    assert (fast["max_tokens"], fast["temperature"]) == (1000, 0.0)
    assert other["model"] == "openai/gpt-4o" and "reasoning" not in other


def test_switch_off_and_explicit_model_are_left_alone(sent: list[dict[str, Any]]) -> None:
    with stage_attribution(int(Stage.CODE_GENERATION)):
        _client(by_stage=False).chat(_ASK)
        _client().chat(_ASK, model="openai/gpt-4o-mini")
        _client(code="qwen/qwen3.7-flash").chat(_ASK)
    assert [b["model"] for b in sent] == [
        "openai/gpt-4o",
        "openai/gpt-4o-mini",
        "qwen/qwen3.7-flash",
    ]
    assert "reasoning" not in sent[0] and "reasoning" not in sent[1]


def test_code_is_reviewed_by_a_model_that_cannot_have_written_it(
    sent: list[dict[str, Any]],
) -> None:
    profile = TASK_PROFILES["code_review"]
    with stage_attribution(int(Stage.CODE_GENERATION)):
        _client().chat(_ASK, task="code_review")
        # The reviewer now writes the code, so the next one reviews.
        _client(code=profile.primary).chat(_ASK, task="code_review")
        _client(code_review=TASK_PROFILES["code"].primary).chat(_ASK, task="code_review")
        _client(by_stage=False).chat(_ASK, task="code_review")
    assert [b["model"] for b in sent] == [
        profile.primary,
        profile.fallbacks[0],
        profile.primary,
        "openai/gpt-4o",
    ]
    assert sent[0]["reasoning"] == {"effort": profile.effort}


def test_images_go_to_the_vision_model(sent: list[dict[str, Any]], tmp_path: Any) -> None:
    png = tmp_path / "f.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    with stage_attribution(int(Stage.RESULT_ANALYSIS)):
        _client().chat([image_message("read this", [png])])
    assert sent[0]["model"] == TASK_PROFILES["vision"].primary
    assert sent[0]["reasoning"] == {"effort": TASK_PROFILES["vision"].effort}


def test_rerank_returns_the_order_and_rejects_a_partial_answer(
    sent: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = LLMConfig(base_url="https://openrouter.ai/api/v1", api_key="k")
    assert rerank(config, "topic", ["a", "b", "c"]) == [2, 1, 0]
    assert sent[0]["model"] == RERANK_MODEL
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda *a, **k: io.BytesIO(b'{"results": [{"index": 0}]}')
    )
    with pytest.raises(ValueError, match="1 results for 2"):
        rerank(config, "topic", ["a", "b"])
