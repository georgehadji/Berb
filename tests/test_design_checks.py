"""Checks fixed in the plan at stage 9, printed by the program, decided by code at stage 14."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from berb.config import RCConfig
from berb.experiment.checks import (
    CheckStatus,
    Purpose,
    checks_block,
    evaluate,
    planned_checks,
    read_check,
    read_values,
)
from berb.experiment.sandbox import parse_metrics, statements_block
from berb.llm import cost_tracker
from berb.llm.cost_tracker import SpendingLimitReachedError
from berb.pipeline.stage_impls import _experiment_design as design
from berb.pipeline.verified_registry import VerifiedRegistry
from berb.reasoning.pre_mortem import find_risks, revise_plan

TOPIC = "Which modulation spectrum sets transport through cantori of the Chirikov standard map?"
PLAN = {
    "objectives": ["H1 is refuted if the ratio is above 1.5"],
    "baselines": [{"name": "unmodulated"}],
    "proposed_methods": [{"name": "white_noise"}],
    "ablations": [{"name": "longer_time"}],
}


def _risk(name: str = "step_size", **changes: Any) -> dict[str, Any]:
    return {
        "name": name,
        "quantity": "relative change of the median time at half the step",
        "comparator": "lt",
        "limit": 0.05,
        "meaning": "the times depend on the step",
    } | changes


def _check(**changes: Any) -> Any:
    check = read_check(_risk(**changes), Purpose.FAILURE)
    assert check is not None
    return check


@pytest.mark.parametrize(
    "changes",
    [
        {"limit": None},
        {"limit": "small"},
        {"limit": True},
        {"limit": float("nan")},
        {"comparator": "about"},
        {"comparator": ["lt"]},
        {"quantity": ""},
        {"meaning": None},
        {"name": "Step size"},
    ],
)
def test_a_risk_that_code_cannot_decide_is_dropped(changes: dict[str, Any]) -> None:
    reply = json.dumps({"risks": [_risk(**changes), _risk("usable")]})
    checks = find_risks("plan", "H1", ask=lambda _: reply)
    assert checks is not None and [c.name for c in checks] == ["usable"]


def test_the_two_questions_give_at_most_six_checks_with_their_purpose() -> None:
    prompts: list[str] = []

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        return json.dumps({"risks": [_risk(f"risk_{len(prompts)}_{i}") for i in range(9)]})

    checks = find_risks("the plan", "the hypotheses", ask=ask) or ()
    assert [c.purpose for c in checks] == [Purpose.FAILURE] * 4 + [Purpose.RIVAL] * 2
    assert all("the plan" in p and "the hypotheses" in p for p in prompts)
    assert '{"risks": [{"name"' in prompts[0]


def test_no_answer_is_not_the_same_as_no_risk() -> None:
    def outage(_: str) -> str:
        raise ConnectionError("down")

    def refused(_: str) -> str:
        raise SpendingLimitReachedError("limit")

    assert find_risks("plan", "H1", ask=outage) is None
    assert find_risks("plan", "H1", ask=lambda _: '{"risks": []}') == ()
    with pytest.raises(SpendingLimitReachedError):
        find_risks("plan", "H1", ask=refused)


def test_the_revision_changes_neither_the_checks_nor_the_rules() -> None:
    check = _check()
    reply = PLAN | {
        "objectives": ["H1 is refuted if the ratio is above 9"],
        "ablations": [{"name": "half_step"}],
        "checks": [],
        "extra": 1,
    }
    revised = revise_plan(PLAN, (check,), ask=lambda _: json.dumps(reply))
    assert revised["objectives"] == PLAN["objectives"]
    assert revised["ablations"] == [{"name": "half_step"}]
    assert planned_checks(revised) == (check,)
    assert "extra" not in revised

    lost = revise_plan(PLAN, (check,), ask=lambda _: json.dumps({"ablations": []}))
    assert lost == PLAN | {"checks": [check.to_dict()]}


def test_what_a_run_prints_decides_each_check() -> None:
    def status(stdout: str, **changes: Any) -> tuple[CheckStatus, float | None]:
        (result,) = evaluate([_check(**changes)], read_values(stdout))
        return result.status, result.value

    assert status("check: step_size = 0.01") == (CheckStatus.PASSED, 0.01)
    assert status("check: step_size = 0.05") == (CheckStatus.FAILED, 0.05)
    assert status("check: step_size = 0.05", comparator="lte")[0] is CheckStatus.PASSED
    assert status("check: step_size = 0.01\n check: step_size = 0.2") == (CheckStatus.FAILED, 0.2)
    for nothing in ("", "check: other = 0.01", "check: step_size = NaN", "check: step_size = ok"):
        assert status(nothing) == (CheckStatus.NOT_MEASURED, None)


def test_check_lines_are_no_results() -> None:
    result = "condition=white_noise seed=1 t: 100.0"
    assert parse_metrics(f"{result}\ncheck: step_size = 0.01\ncheck: a_b: 3") == parse_metrics(
        result
    )


def test_every_reader_of_the_statements_gets_the_checks() -> None:
    results = evaluate(
        [_check(), _check(name="other_cause")], read_values("check: step_size = 0.2")
    )
    summary = {"checks": [r.to_dict() for r in results]}
    block = statements_block(summary)
    assert "FAILED step_size (failure)" in block and "0.2, required < 0.05" in block
    assert "NOT MEASURED other_cause" in block
    verdict = "verdict: H1 supported"
    assert verdict in statements_block(summary | {"statements": [verdict]})
    assert checks_block(summary) in statements_block(summary | {"statements": [verdict]})
    assert checks_block({}) == ""


class _LLM:
    """Answers by what the prompt asks for."""

    def __init__(self, risks: str) -> None:
        self.risks = risks
        self.tasks: list[str | None] = []

    def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> SimpleNamespace:
        prompt = messages[-1]["content"]
        self.tasks.append(kwargs.get("task"))
        if "conclusion turned out to be wrong" in prompt:
            return SimpleNamespace(content=self.risks, model="m")
        if "Another\nexplanation" in prompt:
            return SimpleNamespace(content="no idea", model="m")
        many = [{"name": f"case_{i}"} for i in range(30)]
        return SimpleNamespace(content=json.dumps(PLAN | {"ablations": many}), model="m")


def _config(tmp_path: Path, **experiment: Any) -> RCConfig:
    data = {
        "project": {"name": "checks", "mode": "docs-first"},
        "research": {"topic": TOPIC, "domains": ["physics"]},
        "runtime": {"timezone": "UTC"},
        "notifications": {"channel": "console"},
        "knowledge_base": {"backend": "markdown", "root": str(tmp_path / "kb")},
        "openclaw_bridge": {},
        "llm": {"provider": "openai-compatible", "base_url": "http://x", "api_key_env": "X"},
        "experiment": experiment,
    }
    return RCConfig.from_dict(data, project_root=tmp_path, check_paths=False)


def _design(tmp_path: Path, config: RCConfig, llm: _LLM) -> dict[str, Any]:
    stage = tmp_path / "stage-09"
    stage.mkdir(exist_ok=True)
    design._execute_experiment_design(stage, tmp_path, config, None, llm=llm)  # type: ignore[arg-type]
    plan = yaml.safe_load((stage / "exp_plan.yaml").read_text(encoding="utf-8"))
    assert isinstance(plan, dict)
    return plan


def test_stage_9_adds_the_checks_and_keeps_the_limit_of_conditions(tmp_path: Path) -> None:
    llm = _LLM(json.dumps({"risks": [_risk()]}))
    plan = _design(tmp_path, _config(tmp_path, design_checks=True), llm)
    assert [c.name for c in planned_checks(plan)] == ["step_size"]
    assert sum(len(plan[s]) for s in ("baselines", "proposed_methods", "ablations")) <= 8
    assert llm.tasks.count("review_second") == 2


def test_without_the_setting_money_or_an_answer_the_plan_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    on, risks = _config(tmp_path, design_checks=True), json.dumps({"risks": [_risk()]})
    off = replace(on, experiment=replace(on.experiment, design_checks=False))
    usual = _design(tmp_path, off, _LLM(risks))
    assert "checks" not in usual

    assert _design(tmp_path, on, _LLM("no idea")) == usual

    tracker = cost_tracker.CostTracker()
    monkeypatch.setattr(tracker, "can_afford", lambda *_: False)
    monkeypatch.setattr(design, "get_cost_tracker", lambda: tracker)
    llm = _LLM(risks)
    assert _design(tmp_path, on, llm) == usual
    assert "review_second" not in llm.tasks


def test_stage_14_reports_the_checks_and_leaves_the_verdict(tmp_path: Path) -> None:
    from berb.adapters import AdapterBundle
    from berb.pipeline.stage_impls._analysis import _execute_result_analysis

    verdict = "verdict: H1 supported, ratio 1.2, limit 1.5"
    runs = tmp_path / "stage-12" / "runs"
    runs.mkdir(parents=True)
    stdout = f"condition=white_noise seed=1 t: 100.0\ncheck: step_size = 0.0731\n{verdict}"
    run = {"run_id": "run-1", "metrics": {"white_noise/t": 100.0, "t": 100.0}, "stdout": stdout}
    (runs / "run-1.json").write_text(json.dumps(run), encoding="utf-8")
    (tmp_path / "stage-09").mkdir()
    stage = tmp_path / "stage-14"
    stage.mkdir()

    def summary(plan: dict[str, Any]) -> dict[str, Any]:
        (tmp_path / "stage-09" / "exp_plan.yaml").write_text(yaml.dump(plan), encoding="utf-8")
        _execute_result_analysis(stage, tmp_path, _config(tmp_path), AdapterBundle())
        read = json.loads((stage / "experiment_summary.json").read_text(encoding="utf-8"))
        assert isinstance(read, dict)
        return read

    without = summary(PLAN)
    with_checks = summary(PLAN | {"checks": [_check().to_dict()]})
    (entry,) = with_checks.pop("checks")
    assert (entry["status"], entry["value"]) == ("failed", 0.0731)
    for one in (without, with_checks):
        one.pop("generated")
    assert with_checks == without and without["statements"] == [verdict]
    assert "checks" in json.loads((stage / "experiment_summary.json").read_text("utf-8"))
    assert VerifiedRegistry.from_run_dir(tmp_path).is_verified(0.0731)
