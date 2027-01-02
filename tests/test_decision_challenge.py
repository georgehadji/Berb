"""Stage 15: a decision that conflicts with the run is argued once and decided by a third vendor."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from berb.adapters import AdapterBundle
from berb.config import RCConfig
from berb.llm import cost_tracker
from berb.llm.cost_tracker import SpendingLimitReachedError
from berb.pipeline.stage_impls import _objections as glue
from berb.pipeline.stage_impls._analysis import _execute_research_decision
from berb.reasoning.debate import Doubt, challenge, find_doubt
from berb.review.panel import Reply

VERDICTS = ["verdict: H1 refuted, ratio 2.4, limit 1.5", "verdict: H2 undecided, ratio 1.6"]
SUMMARY = {"statements": VERDICTS}
FAILED = {"checks": [{"name": "step_size", "status": "failed"}]}
QUOTE = "the median time changed by 40% at half the step"
EVIDENCE = f"In the control run {QUOTE}. {VERDICTS[0]}."
DOUBT = Doubt("checks failed", "refine")


@pytest.mark.parametrize(
    ("decision", "summary", "alternative"),
    [
        ("proceed", SUMMARY, None),
        ("proceed", SUMMARY | FAILED, "refine"),
        ("refine", SUMMARY, "proceed"),
        ("pivot", SUMMARY, "proceed"),
        ("refine", {"statements": VERDICTS[:1]}, None),
        ("refine", {"statements": ["verdict: refuted", "verdict: undecided"]}, "proceed"),
        ("refine", {"statements": ["note: H1 and H2 need more time"]}, None),
        ("refine", {}, None),
        ("proceed", "broken", None),
    ],
)
def test_code_finds_the_doubtful_decisions(
    decision: str, summary: object, alternative: str | None
) -> None:
    doubt = find_doubt(decision, "## H1\n...\n## H2\n...", summary)
    assert (doubt.alternative if doubt else None) == alternative


def _says(model: str, **reply: Any) -> Any:
    return lambda _prompt: Reply(json.dumps(reply), model)


ATTACK = _says("openai/a", argument="the step is too large", quote=QUOTE)
DEFENCE = _says("anthropic/b", argument="it is small enough")


def _judge(side: str, quote: str = QUOTE, model: str = "google/c") -> Any:
    """A judge who wants *side* to win, wherever it stands."""

    def ask(prompt: str) -> Reply:
        answer = "A" if f"A, for {side}" in prompt else "B" if f"B, for {side}" in prompt else side
        return Reply(json.dumps({"answer": answer, "quote": quote}), model)

    return ask


@pytest.mark.parametrize(
    ("attack", "defence", "judge", "after"),
    [
        (ATTACK, DEFENCE, _judge("REFINE"), "refine"),
        (ATTACK, DEFENCE, _judge("PROCEED"), "proceed"),
        (ATTACK, DEFENCE, _judge("neither"), "proceed"),
        (ATTACK, DEFENCE, _judge("REFINE", "the results are all plainly wrong"), "proceed"),
        (ATTACK, DEFENCE, _judge("REFINE", model="openai/x"), "proceed"),
        (ATTACK, DEFENCE, lambda _: Reply("no idea", "google/c"), "proceed"),
        (ATTACK, _says("openai/b", argument="fine"), _judge("REFINE"), "proceed"),
        (ATTACK, _says("anthropic/b"), _judge("REFINE"), "proceed"),
        (_says("openai/a", argument="", quote=""), DEFENCE, _judge("REFINE"), "proceed"),
        (
            _says("openai/a", argument="bad", quote="an invented sentence of the run"),
            DEFENCE,
            _judge("REFINE"),
            "proceed",
        ),
    ],
)
def test_only_a_third_vendor_with_a_real_quote_changes_the_decision(
    attack: Any, defence: Any, judge: Any, after: str
) -> None:
    result = challenge("proceed", DOUBT, EVIDENCE, challenger=attack, defender=defence, judge=judge)
    assert result.after == after
    assert result.outcome


def test_the_spending_limit_is_passed_on() -> None:
    def refuse(_prompt: str) -> Reply:
        raise SpendingLimitReachedError("limit")

    with pytest.raises(SpendingLimitReachedError):
        challenge("proceed", DOUBT, EVIDENCE, challenger=refuse, defender=DEFENCE, judge=DEFENCE)


class _LLM:
    def __init__(self, decision: str) -> None:
        self.decision = decision
        self.tasks: list[str | None] = []

    def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> SimpleNamespace:
        task = kwargs.get("task")
        self.tasks.append(task)
        if task is None:
            return SimpleNamespace(content=f"## Decision\n{self.decision}\n", model="anthropic/b")
        speaker = {"review_second": ATTACK, "reasoning": DEFENCE, "review": _judge("REFINE")}[task]
        reply = speaker(messages[-1]["content"])
        return SimpleNamespace(content=reply.text, model=reply.model)


def _decide(tmp_path: Path, llm: _LLM, *, on: bool = True) -> tuple[str | None, Path]:
    data = {
        "project": {"name": "challenge", "mode": "docs-first"},
        "research": {"topic": "cantori of the standard map", "challenge_decision": on},
        "runtime": {"timezone": "UTC"},
        "notifications": {"channel": "console"},
        "knowledge_base": {"backend": "markdown", "root": str(tmp_path / "kb")},
        "openclaw_bridge": {},
        "llm": {"provider": "openrouter", "base_url": "http://x", "api_key_env": "X"},
        "models": {"by_stage": True},
    }
    config = RCConfig.from_dict(data, project_root=tmp_path, check_paths=False)
    for name, text in {
        "stage-08/hypotheses.md": "## H1\nThe ratio is below 1.5.",
        "stage-14/analysis.md": EVIDENCE,
        "stage-14/experiment_summary.json": json.dumps(SUMMARY | FAILED),
    }.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    stage = tmp_path / "stage-15"
    stage.mkdir(exist_ok=True)
    result = _execute_research_decision(stage, tmp_path, config, AdapterBundle(), llm=llm)  # type: ignore[arg-type]
    return result.decision, stage


def test_stage_15_changes_a_doubtful_decision_and_keeps_the_exchange(tmp_path: Path) -> None:
    decision, stage = _decide(tmp_path, _LLM("PROCEED"))
    assert decision == "refine"
    text = (stage / "decision.md").read_text(encoding="utf-8")
    assert QUOTE in text and "first decision was PROCEED" in text
    assert json.loads((stage / "decision_structured.json").read_text())["decision"] == "refine"
    assert json.loads((stage / "decision_challenge.json").read_text())["before"] == "proceed"


def test_stage_15_pays_nothing_more_without_the_setting_or_money(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = _LLM("PROCEED")
    decision, stage = _decide(tmp_path, llm, on=False)
    assert (decision, llm.tasks) == ("proceed", [None])
    assert not (stage / "decision_challenge.json").exists()

    tracker = cost_tracker.CostTracker()
    monkeypatch.setattr(tracker, "can_afford", lambda *_: False)
    monkeypatch.setattr(glue, "get_cost_tracker", lambda: tracker)
    llm = _LLM("PROCEED")
    decision, _ = _decide(tmp_path, llm)
    assert (decision, llm.tasks) == ("proceed", [None])
