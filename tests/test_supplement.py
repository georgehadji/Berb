"""Stage 19: a small extra run answers a comment by a rule that was fixed before its program."""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from berb.adapters import AdapterBundle
from berb.config import ExperimentConfig
from berb.experiment import julia_review, supplement
from berb.experiment.checks import Check, Purpose, Threshold
from berb.experiment.sandbox import SandboxResult
from berb.pipeline.paper_verifier import unsupported_in_markdown
from berb.pipeline.stage_impls._export import _package_code_release
from berb.pipeline.stage_impls._review import _execute_paper_revision
from berb.pipeline.verified_registry import VerifiedRegistry
from berb.review.consensus import Stop
from berb.review.corrections import Proposal
from tests.test_berb_julia import MAIN, MAP
from tests.test_correction_loop import _LLM, CLAIM, EDIT, OPEN, _config, _loop, _prepare, _state

RULE = Check("start_effect", Threshold("ratio of the times", "lt", 1.5), Purpose.FAILURE, "it does")
PLAN = supplement.Supplement("c1", "Does the start matter?", "start elsewhere", (RULE,), 60)
GOOD = {"problems": [], "tests_the_plan": True, "known_result": {"right": True}}
OUTPUT = (
    "condition=near seed=1 t: 42.5\ncheck: start_effect = 1.23\nverdict: supported\nnote: short\n"
)


def _done(stdout: str = OUTPUT, **changes: Any) -> SandboxResult:
    values: dict[str, Any] = {"returncode": 0, "stderr": "", "elapsed_sec": 1.0} | changes
    return SandboxResult(stdout=stdout, metrics={"near/1/t": 42.5}, **values)


def _carry_out(folder: Path, done: SandboxResult, review: dict[str, Any] = GOOD) -> Any:
    def rewrite(_: str) -> dict[str, str]:
        rule = json.loads((folder / supplement.RULE_FILE).read_text(encoding="utf-8"))
        assert rule["checks"][0]["limit"] == 1.5  # fixed before the program is written
        return {"main.jl": "x"}

    return supplement.carry_out(
        folder,
        PLAN,
        {"main.jl": "old"},
        ExperimentConfig(metric_key="t"),
        topic="maps",
        rewrite=rewrite,
        ask_reviewer=lambda _: dict(review),
        run=lambda project, seconds: done,
    )


@pytest.fixture
def unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without Julia: the checks of the program find nothing."""
    monkeypatch.setattr(julia_review, "_problems", lambda *_: "")


@pytest.mark.usefixtures("unchecked")
def test_code_decides_by_the_saved_rule_and_a_finished_run_is_not_repeated(tmp_path: Path) -> None:
    result = _carry_out(tmp_path, _done()).result
    assert result["checks"][0]["status"] == "passed" and result["checks"][0]["value"] == 1.23
    assert result["statements"] == ["note: short"]  # the program's own verdict does not count
    text = supplement.describe(result)
    assert "1.23" in text and "< 1.5, kept" in text and "42.5" in text and supplement.LABEL in text
    again = _carry_out(tmp_path, _done(returncode=1))
    assert again.result == result


@pytest.mark.usefixtures("unchecked")
def test_the_first_rule_stays(tmp_path: Path) -> None:
    supplement.fix_rule(tmp_path, PLAN)
    easier = supplement.Supplement("c1", "q", "m", (), 999)
    assert supplement.fix_rule(tmp_path, easier) == PLAN


@pytest.mark.usefixtures("unchecked")
@pytest.mark.parametrize(
    ("done", "review", "why"),
    [
        (_done(timed_out=True, returncode=-1), GOOD, "did not finish within 60"),
        (_done(returncode=1, stderr="boom"), GOOD, "boom"),
        (_done("nothing"), GOOD, "did not measure start_effect"),
        (_done("check: start_effect = NaN"), GOOD, "did not measure start_effect"),
        (_done(), {}, "no second model"),
        (_done(), GOOD | {"tests_the_plan": False}, "was refused"),
    ],
)
def test_any_failure_gives_no_result(
    tmp_path: Path, done: SandboxResult, review: dict[str, Any], why: str
) -> None:
    outcome = _carry_out(tmp_path, done, review)
    assert outcome.result is None and why in outcome.failure
    assert not (tmp_path / supplement.RESULT_FILE).exists()


def test_a_program_that_misses_its_known_result_does_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(julia_review, "_problems", lambda *_: "The known result was not reproduced")
    outcome = _carry_out(tmp_path, _done())
    assert outcome.result is None and "known result" in outcome.failure


def test_a_run_without_a_usable_rule_is_not_designed() -> None:
    def ask(checks: list[dict[str, Any]]) -> Any:
        reply = json.dumps({"question": "q", "method": "m", "checks": checks})
        return supplement.design("c1", "comment", "evidence", lambda _: reply, 60)

    raw = {k: v for k, v in RULE.to_dict().items() if k != "purpose"}
    assert ask([raw]).checks == (RULE,)
    assert ask([]) is None and ask([raw | {"limit": "small"}]) is None


def test_the_new_numbers_are_known_and_the_main_results_do_not_move(tmp_path: Path) -> None:
    main = {
        "metric_key": "t",
        "best_run": {"metrics": {"near/1/t": 80.0, "primary_metric": 80.0}},
        "condition_summaries": {"near": {"metrics": {"t": 80.0}}},
    }
    (tmp_path / "experiment_summary_best.json").write_text(json.dumps(main), encoding="utf-8")
    before = VerifiedRegistry.from_run_dir(tmp_path, best_only=True)
    paper = "# Results\n\nThe time was 42.5 and the ratio 1.23.\n"
    assert unsupported_in_markdown(paper, tmp_path)

    extra = {
        "metric_key": "t",
        "best_run": {"metrics": {"near/1/t": 42.5, "primary_metric": 999.0}},
        "checks": [{"name": "start_effect", "value": 1.23, "limit": 1.5}],
    }
    (tmp_path / "stage-19").mkdir()
    saved = tmp_path / "stage-19" / supplement.SUPPLEMENTS
    saved.write_text(json.dumps([extra]), encoding="utf-8")
    after = VerifiedRegistry.from_run_dir(tmp_path, best_only=True)
    assert unsupported_in_markdown(paper, tmp_path) == []
    assert after.primary_metric == before.primary_metric == 80.0
    assert after.conditions == before.conditions


def test_a_measured_comment_goes_back_to_the_author_once() -> None:
    wanted = {OPEN.id: Proposal("experiment", "a number is missing")}
    result, events = _loop(_state(OPEN), [wanted, EDIT], measure=lambda *_: "")
    assert result.stop is Stop.CONVERGED and events[0]["measured"] == [OPEN.id]
    result, _ = _loop(_state(OPEN), [wanted, wanted], measure=lambda *_: "")
    assert result.stop is Stop.NEEDS_PERSON
    result, _ = _loop(_state(OPEN), [wanted], measure=lambda *_: "it crashed")
    assert result.stop is Stop.NEEDS_PERSON and "it crashed" in result.state.for_person[OPEN.id]


class _Lab(_LLM):
    """The author asks for a run, gets its number and states it."""

    def __init__(self, label: str) -> None:
        super().__init__()
        self.label = label

    def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> SimpleNamespace:
        task, prompt = kwargs.get("task"), messages[-1]["content"]
        raw = {k: v for k, v in RULE.to_dict().items() if k != "purpose"}
        reply = ""
        if task == "writing" and "You are the author" in prompt:
            found = re.search(r"ratio of the times: ([\d.]+)", prompt)
            answer: dict[str, Any] = {"id": OPEN.id, "action": "experiment", "why": "no number"}
            if found:
                text = f"A run {self.label} gave a ratio of {found[1]} near the origin."
                answer |= {"action": "edit", "edits": [{"passage": CLAIM, "text": text}]}
            reply = json.dumps({"answers": [answer]})
        elif task == "reasoning":
            reply = json.dumps({"question": "q", "method": "m", "checks": [raw]})
        elif task == "code":
            main = MAIN + '\nprintln("check: start_effect = ", exponent(10.0, 9, 1000) / log(5))\n'
            main = main.replace("lyapunov: ", "primary_metric: ")
            reply = f"```filename:main.jl\n{main}\n```\n\n```filename:map.jl\n{MAP}\n```"
        elif task == "code_review":
            reply = json.dumps(GOOD)
        if not reply or "Answer one question" in prompt:
            return super().chat(messages, **kwargs)
        self.tasks.append(task)
        return SimpleNamespace(content=reply, model=task)


@pytest.mark.skipif(shutil.which("julia") is None, reason="Julia is not installed")
@pytest.mark.parametrize("label", [supplement.LABEL, "of the program"])
def test_stage_19_makes_the_run_and_the_paper_says_when(tmp_path: Path, label: str) -> None:
    config, llm = _config(tmp_path, max_experiments=5), _Lab(label)
    assert config.writing.refinement.max_experiments == 2
    config = replace(config, experiment=replace(config.experiment, mode="sandbox"))
    stage = _prepare(tmp_path, config, llm)
    summary = tmp_path / "stage-14" / "experiment_summary.json"
    before = summary.read_bytes()
    _execute_paper_revision(stage, tmp_path, config, AdapterBundle(), llm=llm)  # type: ignore[arg-type]
    paper = (stage / "paper_revised.md").read_text(encoding="utf-8")
    left = json.loads((stage / "open_points.json").read_text(encoding="utf-8"))
    assert summary.read_bytes() == before
    if label == supplement.LABEL:
        assert "gave a ratio of" in paper and left["stop"] == "converged"
        export = tmp_path / "stage-22"
        export.mkdir()
        _package_code_release(export, tmp_path, paper)
        assert (export / "code" / "extra_run_1" / "main.jl").is_file()
    else:
        assert CLAIM in paper and supplement.LABEL in left["open"][0]["why"]


def test_without_the_setting_a_wanted_run_goes_to_the_person(tmp_path: Path) -> None:
    config, llm = _config(tmp_path), _Lab("")
    stage = _prepare(tmp_path, config, llm)
    _execute_paper_revision(stage, tmp_path, config, AdapterBundle(), llm=llm)  # type: ignore[arg-type]
    assert "code" not in llm.tasks
    assert json.loads((stage / "open_points.json").read_text("utf-8"))["stop"] == "needs_person"
