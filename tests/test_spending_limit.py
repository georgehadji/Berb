"""A run never spends more than `llm.max_cost_usd`, resumed parts included."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from berb.adapters import AdapterBundle
from berb.llm.client import LLMClient, LLMConfig, LLMResponse
from berb.llm.cost_tracker import (
    CostEvent,
    CostTracker,
    SpendingLimitReachedError,
    get_cost_tracker,
)
from berb.pipeline import runner
from berb.pipeline._helpers import StageResult
from berb.pipeline.stages import Stage, StageStatus
from tests.test_honest_status import _config

OPUS = "anthropic/claude-opus-5.6"


@pytest.fixture(autouse=True)
def _clean_tracker():
    yield
    get_cost_tracker().reset()
    get_cost_tracker().set_limit(0)


def _spend(usd: float, tracker: CostTracker | None = None) -> None:
    (tracker or get_cost_tracker()).record(CostEvent(timestamp=datetime.now(UTC), cost_usd=usd))


def test_a_call_that_could_pass_the_limit_is_refused_and_so_is_every_later_one() -> None:
    tracker = CostTracker()
    tracker.set_limit(5, earlier_usd=3)
    _spend(1.5, tracker)
    with pytest.raises(SpendingLimitReachedError, match=r"\$5\.00"), tracker.reserve(0.6):
        pass
    with pytest.raises(SpendingLimitReachedError), tracker.reserve(0.01):
        pass
    assert tracker.limit_reached


def test_without_a_limit_nothing_is_refused() -> None:
    tracker = CostTracker()
    _spend(100, tracker)
    with tracker.reserve(100):
        pass
    assert not tracker.limit_reached


def test_parallel_calls_wait_for_each_other_near_the_limit() -> None:
    tracker = CostTracker()
    tracker.set_limit(1)
    running, most = 0, 0
    lock = threading.Lock()

    def call() -> None:
        nonlocal running, most
        with tracker.reserve(0.6):
            with lock:
                running += 1
                most = max(most, running)
            time.sleep(0.02)
            _spend(0.01, tracker)
            with lock:
                running -= 1

    threads = [threading.Thread(target=call) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert most == 1
    assert tracker.total_usd() == pytest.approx(0.04)
    assert not tracker.limit_reached


def test_the_estimate_counts_reasoning_tokens_at_the_listed_price() -> None:
    # 16,000 + 32,000 tokens at $20 per million, and 1,000 prompt tokens at $4.
    longest = LLMClient._longest_answer(OPUS, 16_000, "high")
    assert CostTracker().most_usd(OPUS, 2_000, longest) == pytest.approx(0.964)


def test_the_client_sends_nothing_past_the_limit_and_tries_no_other_model(monkeypatch) -> None:
    client = LLMClient(
        LLMConfig(base_url="https://x", api_key="k", primary_model=OPUS, fallback_models=["m"])
    )
    sent: list[str] = []

    def fake(model: str, *_: Any, **__: Any) -> LLMResponse:
        sent.append(model)
        _spend(0.5)
        return LLMResponse(content="ok", model=model)

    monkeypatch.setattr(client, "_raw_call", fake)
    get_cost_tracker().reset()
    get_cost_tracker().set_limit(0.9)
    messages = [{"role": "user", "content": "hi"}]
    assert client.chat(messages, max_tokens=30_000).content == "ok"
    with pytest.raises(SpendingLimitReachedError):
        client.chat(messages, max_tokens=30_000)
    assert sent == [OPUS]


async def _run(tmp_path: Path, limit: float, from_stage: Stage = Stage.TOPIC_INIT) -> list[Any]:
    config = _config()
    return await runner.execute_pipeline(
        run_dir=tmp_path,
        run_id="rc-limit",
        config=replace(config, llm=replace(config.llm, max_cost_usd=limit)),
        adapters=AdapterBundle(),
        from_stage=from_stage,
        reset_cost_tracker=True,
    )


async def test_a_run_stops_at_the_limit_and_a_resume_counts_what_was_spent(
    tmp_path: Path, monkeypatch
) -> None:
    ran: list[Stage] = []

    def fake_stage(stage: Stage, **_: Any) -> StageResult:
        ran.append(stage)
        try:
            with get_cost_tracker().reserve(0.4):
                _spend(0.4)
        except SpendingLimitReachedError:
            pass  # as a stage with a template to fall back on does
        return StageResult(stage=stage, status=StageStatus.DONE, artifacts=())

    monkeypatch.setattr(runner, "execute_stage", fake_stage)
    results = await _run(tmp_path, 1)

    assert ran == [Stage.TOPIC_INIT, Stage.PROBLEM_DECOMPOSE, Stage.SEARCH_STRATEGY]
    assert results[-1].status == StageStatus.FAILED
    assert "Spending limit" in results[-1].error
    checkpoint = json.loads((tmp_path / "checkpoint.json").read_text())
    assert checkpoint["completed_stages"] == [1, 2]
    summary = json.loads((tmp_path / "pipeline_summary.json").read_text())
    assert summary["final_status"] == "stopped"

    ran.clear()
    await _run(tmp_path, 1, Stage.SEARCH_STRATEGY)
    assert ran == [Stage.SEARCH_STRATEGY]
    await _run(tmp_path, 1.3, Stage.SEARCH_STRATEGY)
    assert ran == [Stage.SEARCH_STRATEGY] * 2 + [Stage.LITERATURE_COLLECT]
    report = json.loads((tmp_path / "cost_report.json").read_text())
    assert report["total_cost_usd"] + report["earlier_cost_usd"] == pytest.approx(1.2)


def test_asking_whether_a_step_fits_refuses_nothing() -> None:
    tracker = CostTracker()
    assert tracker.can_afford(1000)
    tracker.set_limit(5, earlier_usd=1)
    _spend(1, tracker)
    assert tracker.can_afford(3)
    assert not tracker.can_afford(3.1)
    assert not tracker.can_afford(1, keep_usd=2.5)
    assert not tracker.refused
    with tracker.reserve(2.5):
        assert not tracker.can_afford(1)
    assert tracker.can_afford(1)
