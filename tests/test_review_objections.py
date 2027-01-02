"""The review by several models: comments, their checks, and the report of stage 18."""

from __future__ import annotations

import itertools
import json
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from berb.adapters import AdapterBundle
from berb.config import RCConfig
from berb.llm import cost_tracker
from berb.llm.cost_tracker import SpendingLimitReachedError
from berb.llm.registry import TASK_PROFILES
from berb.pipeline.stage_impls import _objections as glue
from berb.pipeline.stage_impls._review import _execute_peer_review
from berb.review.blind_check import ask_blind, check_number, decide
from berb.review.objections import (
    Answer,
    EvidenceKind,
    Measurement,
    Objection,
    ObjectionSeverity,
    Side,
    Status,
    merged,
    read_objection,
    settle,
)
from berb.review.panel import QUESTIONS, Reply, Seat, convene
from berb.review.support import check_citations

NUMBER = "White noise shortened the median time by 20% at the larger kick."
CLAIM = "The orbits start on the cantorus itself, so every crossing is isolated."
CITED = "Weak noise slows transport through cantori [kandrup1998phase]."
PAPER = f"# Results\n\n{NUMBER} The rest is fine.\n\n{CLAIM}\n\n{CITED}\n"
VALUES = {"white": {"t": 80.0}, "none": {"t": 100.0}, "red": {"t": 50.0}}


def _raw(passage: str = CLAIM, **changes: Any) -> dict[str, Any]:
    return {
        "passage": passage,
        "claim": "the program starts the orbits elsewhere",
        "severity": "serious",
        "kind": "program",
        "question": "Where do the orbits start?",
        "if_paper_right": "On the cantorus.",
        "if_comment_right": "Near the origin.",
    } | changes


def _objection(**changes: Any) -> Objection:
    found = read_objection(_raw(**changes), PAPER, "review")
    assert found is not None
    return found


def _number(stated: str = "20%", operation: str = "percent", *conditions: str) -> Objection:
    return replace(
        _objection(passage=NUMBER, kind="number"),
        measurement=Measurement(stated, operation, "t", conditions or ("white", "none")),
    )


def test_only_the_allowed_changes_of_status_are_possible() -> None:
    allowed = {
        ("raised", "confirmed"),
        ("raised", "rejected"),
        ("raised", "undecided"),
        ("undecided", "confirmed"),
        ("undecided", "rejected"),
        ("undecided", "undecided"),
        ("confirmed", "resolved"),
        ("rejected", "raised"),
        ("resolved", "raised"),
    }
    for old, new in itertools.product(Status, Status):
        objection = replace(_objection(), status=old)
        if (old.value, new.value) in allowed:
            assert objection.moved_to(new).status is new
        else:
            with pytest.raises(ValueError, match="cannot go"):
                objection.moved_to(new)


@pytest.mark.parametrize(
    "changes",
    [
        {"passage": "The orbits start at a place that the paper never names."},
        {"passage": None},
        {"question": ""},
        {"kind": "taste"},
        {"severity": "fatal"},
        {"if_comment_right": "on the  CANTORUS."},
    ],
)
def test_a_comment_without_a_real_passage_or_question_is_dropped(changes: dict[str, Any]) -> None:
    assert read_objection(_raw(**changes), PAPER, "review") is None


def test_the_same_fault_is_kept_once_with_everyone_who_raised_it() -> None:
    first = _objection(severity="minor")
    same = replace(
        _objection(claim="The program starts the orbits at the origin"),
        raised_by=("review_second",),
    )
    other = _objection(claim="no interval is given")
    kept = merged([first, same, other])
    assert [o.raised_by for o in kept] == [("review", "review_second"), ("review",)]
    assert kept[0].severity is ObjectionSeverity.SERIOUS


def test_seats_of_one_vendor_count_once_and_a_failed_seat_is_missing() -> None:
    def seat(name: str, model: str, text: str) -> Seat:
        return Seat(name, lambda _: Reply(text, model))

    nothing = '{"objections": []}'
    one = json.dumps({"objections": [_raw(), _raw(passage="Invented words of some length.")]})
    result = convene(
        PAPER,
        "evidence",
        [seat("a", "x/1", nothing), seat("b", "x/2", one), seat("c", "y/1", "")],
    )
    assert result.answered == {"a": "x/1", "b": "x/2"}
    assert result.vendors == {"x"}
    assert len(result.objections) == 1 and result.dropped == len(QUESTIONS)


def test_errors_and_method_are_separate_questions_to_every_critic() -> None:
    asked: list[str] = []

    def ask(prompt: str) -> Reply:
        asked.append(prompt)
        # Only the second question gets an answer: the seat still counts.
        return Reply("" if len(asked) == 1 else json.dumps({"objections": [_raw()]}), "x/1")

    result = convene(PAPER, "evidence", [Seat("a", ask)])
    assert [q in p for q, p in zip(QUESTIONS, asked, strict=True)] == [True, True]
    assert result.answered == {"a": "x/1"} and len(result.objections) == 1
    shared = asked[0].index(QUESTIONS[0])
    assert PAPER in asked[0][:shared] and asked[0][:shared] == asked[1][:shared]


def test_the_order_of_the_answers_does_not_tell_which_is_the_papers() -> None:
    first: set[Side] = set()
    for i in range(20):
        objection = replace(_objection(), id=f"{i:08x}")
        prompts: list[str] = []

        def ask(prompt: str, prompts: list[str] = prompts) -> Reply:
            prompts.append(prompt)
            return Reply('{"answer": "A", "quote": "start = (0.0, 0.0) for each orbit"}', "m")

        answer = ask_blind(objection, "start = (0.0, 0.0) for each orbit", ask, by="x")
        assert answer is not None and answer.verified
        shown = "A: On the cantorus." in prompts[0]
        assert answer.side is (Side.PAPER if shown else Side.COMMENT)
        assert objection.passage not in prompts[0] and objection.claim not in prompts[0]
        first.add(answer.side)
    assert first == {Side.PAPER, Side.COMMENT}


@pytest.mark.parametrize(
    "reply",
    [
        '{"answer": "A", "quote": "words that the evidence does not hold"}',
        '{"answer": "A", "quote": ""}',
        '{"answer": "neither", "quote": "start = (0.0, 0.0) for each orbit"}',
        json.dumps({"answer": "A", "quote": CLAIM}),
        "no idea",
    ],
)
def test_without_a_verified_answer_a_comment_stays_undecided(reply: str) -> None:
    evidence = f"start = (0.0, 0.0) for each orbit\n{CLAIM}"
    answer = ask_blind(_objection(), evidence, lambda _: Reply(reply, "m"), by="x")
    assert settle(_objection(), answer).status is Status.UNDECIDED


def test_the_first_verified_answer_decides_and_there_is_no_vote() -> None:
    asked: list[str] = []

    def check(name: str, answer: Answer | None) -> Any:
        def run(_: Objection) -> Answer | None:
            asked.append(name)
            return answer

        return run

    right = Answer(Side.COMMENT, "q", "b", verified=True)
    wrong = Answer(Side.PAPER, "q", "c", verified=True)
    objection, answers = decide(
        _objection(), [check("a", None), check("b", right), check("c", wrong)]
    )
    assert objection.status is Status.CONFIRMED
    assert asked == ["a", "b"] and answers == [right]


def test_a_wrong_number_is_found_without_a_model() -> None:
    def side(objection: Objection) -> Side | None:
        answer = check_number(objection, VALUES)
        return answer.side if answer else None

    assert side(_number()) is Side.PAPER  # 80 against 100 is 20% less
    assert side(_number("27%")) is Side.COMMENT
    assert side(_number("25%")) is None  # true the other way round: 100 against 80
    assert side(_number("80", "value", "white")) is Side.PAPER
    assert side(_number("81", "value", "white")) is Side.COMMENT
    assert side(_number("0.8", "ratio")) is Side.PAPER
    assert side(_number("8.0 \u00d7 10^1", "value", "white")) is Side.PAPER
    # Right for other cases: the reviewer may have named the wrong ones.
    assert side(_number("50", "value", "white")) is None
    assert side(_number("50%")) is None
    for unknown in (_number("1", "sum"), _number("1", "value", "blue"), _number("few")):
        assert side(unknown) is None


def test_a_stated_number_must_stand_in_the_passage() -> None:
    measured = {"stated": "30%", "operation": "percent", "quantity": "t", "conditions": ["a", "b"]}
    assert _objection(passage=NUMBER, kind="number", measurement=measured).measurement is None
    measured["stated"] = "20%"
    assert _objection(passage=NUMBER, kind="number", measurement=measured).measurement is not None


def test_a_citation_is_compared_with_the_text_of_its_source() -> None:
    prompts: list[str] = []
    fault = _raw() | {"sentence": 1, "claim": "the work reports faster transport"}

    def ask(prompt: str) -> Reply:
        prompts.append(prompt)
        return Reply(json.dumps({"faults": [fault, fault | {"sentence": 7}]}), "m")

    sources = {"kandrup1998phase": "Noise accelerates transport.", "other": "not cited"}
    (found,) = check_citations(PAPER, sources, ask, raised_by="literature")
    assert found.passage == CITED and found.cite_key == "kandrup1998phase"
    assert found.kind is EvidenceKind.SOURCE and len(prompts) == 1
    assert check_citations(PAPER, {}, ask, raised_by="literature") == []


def _config(tmp_path: Path, strategy: str = "objections") -> RCConfig:
    data = {
        "project": {"name": "review", "mode": "docs-first"},
        "research": {"topic": "Transport in the Chirikov standard map", "domains": ["physics"]},
        "runtime": {"timezone": "UTC"},
        "notifications": {"channel": "console"},
        "knowledge_base": {"backend": "markdown", "root": str(tmp_path / "kb")},
        "openclaw_bridge": {},
        "llm": {"provider": "openrouter", "base_url": "http://x", "api_key_env": "X"},
        "models": {"by_stage": True},
        "writing": {"refinement": {"strategy": strategy}},
    }
    return RCConfig.from_dict(data, project_root=tmp_path, check_paths=False)


def test_an_unknown_strategy_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="strategy"):
        _config(tmp_path, "vote")


def test_nobody_checks_a_comment_of_their_own_vendor(tmp_path: Path) -> None:
    config = _config(tmp_path)
    answered = {task: TASK_PROFILES[task].primary for task in glue.SEATS}

    def by(kind: str, *raised_by: str) -> list[str]:
        objection = replace(_objection(kind=kind), raised_by=raised_by)
        return glue.checkers(objection, answered, config)

    assert by("argument", "review") == ["review_second", "review_third"]
    assert by("argument", *glue.CRITICS) == ["review"]
    # The program's writer is GPT, and the third seat and code_review are one vendor.
    assert by("program", "review") == ["code_review", "review_third"]
    assert by("program", "review_third") == ["review"]
    assert by("source", "literature") == list(glue.SEATS)


def test_a_small_budget_decides_cheap_and_different_faults_first() -> None:
    first, again = _objection(kind="argument"), _objection(kind="argument", claim="same place")
    other = _objection(passage=NUMBER, kind="program")
    cited = _objection(passage=CITED, kind="source")
    assert glue.in_order_of_checking([first, again, other, cited]) == [cited, first, other, again]


class _LLM:
    """The first critic raises one comment, and whoever checks it finds the line in the program."""

    def __init__(self, error: Exception | None = None) -> None:
        self.tasks: list[str | None] = []
        self.error = error

    def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> SimpleNamespace:
        task, prompt = kwargs.get("task"), messages[-1]["content"]
        self.tasks.append(task)
        if task is None:
            return SimpleNamespace(content="# Reviews", model="m")
        if self.error is not None:
            raise self.error
        reply: dict[str, Any] = {"objections": [], "faults": []}
        if "Answer one question" in prompt:
            right = re.search(r"^([AB]): Near the origin", prompt, re.MULTILINE)
            assert right is not None
            reply = {"answer": right[1], "quote": "start = (0.0, 0.0)  # every orbit"}
        elif task == "review_second":
            reply = {"objections": [_raw(), _raw(NUMBER, severity="minor")]}
        return SimpleNamespace(content=json.dumps(reply), model=TASK_PROFILES[task].primary)


def _run(tmp_path: Path, config: RCConfig, llm: Any) -> tuple[Path, tuple[str, ...]]:
    def write(name: str, text: str) -> None:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    write("stage-17/paper_draft.md", PAPER)
    write("stage-13/experiment_final/main.jl", "start = (0.0, 0.0)  # every orbit\n")
    summary = {"condition_summaries": {k: {"metrics": v} for k, v in VALUES.items()}}
    write("stage-14/experiment_summary.json", json.dumps(summary))
    stage = tmp_path / "stage-18"
    stage.mkdir(exist_ok=True)
    result = _execute_peer_review(stage, tmp_path, config, AdapterBundle(), llm=llm)
    return stage, result.artifacts


def test_stage_18_reports_and_the_usual_review_stays(tmp_path: Path) -> None:
    llm = _LLM()
    stage, artifacts = _run(tmp_path, _config(tmp_path), llm)
    assert artifacts == ("reviews.md", "objections.json", "objections.md")
    assert (stage / "reviews.md").read_text(encoding="utf-8") == "# Reviews"
    report = json.loads((stage / "objections.json").read_text(encoding="utf-8"))
    assert report["vendors"] == ["anthropic", "openai"]
    assert [o["status"] for o in report["objections"]] == ["confirmed", "raised"]
    assert llm.tasks == [*glue.CRITICS, *glue.CRITICS, "code_review", None]
    text = (stage / "objections.md").read_text(encoding="utf-8")
    assert "## Confirmed (1)" in text and "start = (0.0, 0.0)" in text


def test_without_the_setting_money_or_models_stage_18_works_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = _LLM()
    assert _run(tmp_path, _config(tmp_path, "score"), llm)[1] == ("reviews.md",)
    assert llm.tasks == [None]

    _, artifacts = _run(tmp_path, _config(tmp_path), _LLM(ConnectionError("down")))
    assert artifacts[0] == "reviews.md"

    with pytest.raises(SpendingLimitReachedError):
        _run(tmp_path, _config(tmp_path), _LLM(SpendingLimitReachedError("limit")))

    tracker = cost_tracker.CostTracker()
    tracker.set_limit(glue.KEEP_FOR_LATER_STAGES_USD)
    monkeypatch.setattr(glue, "get_cost_tracker", lambda: tracker)
    llm = _LLM()
    stage, _ = _run(tmp_path, _config(tmp_path), llm)
    assert llm.tasks == [None]  # the kept money was not touched, and nothing was refused
    assert json.loads((stage / "objections.json").read_text("utf-8"))["calls_without_money"] == 4
    with tracker.reserve(0.1):
        pass
