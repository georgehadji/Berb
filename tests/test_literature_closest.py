"""Which papers the novelty check reads, and the decision model behind it."""

from __future__ import annotations

import io
import json
import urllib.error
from typing import Any

import pytest

from berb.literature.closest import closest_papers
from berb.literature.models import Paper
from berb.literature.novelty import JUDGED_PAPERS, Claim
from berb.llm import cost_tracker, decisions
from berb.llm.client import LLMConfig
from berb.llm.cost_tracker import CostTracker
from berb.llm.registry import DECISION_MODEL, ModelsConfig, decision_model

OPENROUTER = LLMConfig(base_url="https://openrouter.ai/api/v1", api_key="k")
CLAIM = Claim("noise speeds up transport", ("studies noise", "compares with a period"))
PAPERS = [Paper(f"p{n}", f"paper {n}") for n in range(100)]


@pytest.fixture
def tracker(monkeypatch: pytest.MonkeyPatch) -> CostTracker:
    tracker = CostTracker()
    monkeypatch.setattr(cost_tracker, "get_cost_tracker", lambda: tracker)
    return tracker


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch, tracker: CostTracker) -> dict[str, Any]:
    """OpenRouter: the reranker keeps the order, the decision model prefers the last papers."""
    state: dict[str, Any] = {"decisions": [], "rerank": [], "errors": []}

    def urlopen(request: Any, timeout: float = 0) -> io.BytesIO:
        body = json.loads(request.data)
        endpoint = request.full_url.rsplit("/", 1)[1]
        state[endpoint].append(body)
        if endpoint == "rerank":
            answer: dict[str, Any] = {
                "results": [{"index": i} for i in range(len(body["documents"]))]
            }
        else:
            if state["errors"]:
                raise urllib.error.HTTPError("u", state["errors"].pop(), "no", None, None)  # type: ignore[arg-type]
            number = int(body["state"]["text"].split()[1].strip("."))
            answer = {
                "answers": {
                    key: {"type": "noul", "noul": number / 100} for key in body["questions"]
                },
                "usage": {"input_tokens": 500, "cost": 0.00002},
            }
        return io.BytesIO(json.dumps(answer).encode())

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    monkeypatch.setattr(decisions.time, "sleep", lambda _s: None)
    return state


def _numbers(papers: list[Paper]) -> list[int]:
    return [int(p.paper_id[1:]) for p in papers]


def test_both_models_choose_and_every_paper_is_scored_on_every_criterion(service, tracker):
    chosen = _numbers(closest_papers(OPENROUTER, DECISION_MODEL, CLAIM, PAPERS))

    assert chosen == [*range(99, 59, -1), *range(20)]
    assert len(service["decisions"]) == len(PAPERS)
    asked = service["decisions"][0]
    assert asked["model"] == DECISION_MODEL
    for question, criterion in zip(asked["questions"].values(), CLAIM.criteria, strict=True):
        assert criterion in question["instructions"]
    assert service["rerank"][0]["query"] == " ".join((CLAIM.text, *CLAIM.criteria))
    assert tracker.total_usd() == pytest.approx(0.002)


def test_a_paper_that_both_choose_is_read_once(service):
    chosen = _numbers(closest_papers(OPENROUTER, DECISION_MODEL, CLAIM, PAPERS[:50]))

    assert len(chosen) == len(set(chosen)) == 50


@pytest.mark.parametrize("model", ["", DECISION_MODEL])
def test_without_scores_the_reranker_decides(service, model):
    service["errors"] = [402] * 100
    chosen = _numbers(closest_papers(OPENROUTER, model, CLAIM, PAPERS))

    assert chosen == list(range(JUDGED_PAPERS))
    assert bool(service["decisions"]) is bool(model)


def test_few_papers_are_all_read_without_scoring(service):
    few = PAPERS[:JUDGED_PAPERS]

    assert closest_papers(OPENROUTER, DECISION_MODEL, CLAIM, few) == few
    assert not service["decisions"]


def test_other_providers_are_not_asked(service):
    direct = LLMConfig(base_url="https://api.openai.com/v1", api_key="k")

    assert _numbers(closest_papers(direct, DECISION_MODEL, CLAIM, PAPERS)) == list(range(40))
    assert not service["decisions"] and not service["rerank"]


def test_a_busy_service_is_asked_again(service):
    service["errors"] = [429, 503]

    assert decisions.try_score_texts(OPENROUTER, "m", ["paper 7."], ["q"]) == [[0.07]]
    assert len(service["decisions"]) == 3


def test_scoring_that_does_not_fit_the_limit_leaves_the_money_for_later(service, tracker):
    tracker.set_limit(0.05)

    assert decisions.try_score_texts(OPENROUTER, "m", ["paper 7."], ["q"]) is None
    assert not service["decisions"]
    assert not tracker.refused


def test_the_setting_switches_it_off():
    from types import SimpleNamespace

    from berb.config import _parse_models_config

    assert decision_model(SimpleNamespace(models=ModelsConfig())) == DECISION_MODEL
    assert decision_model(SimpleNamespace(models=_parse_models_config({"decisions": False}))) == ""
