"""Stage 19: confirmed comments are answered passage by passage, and the text is read again."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from berb.adapters import AdapterBundle
from berb.config import RCConfig
from berb.integrity.revision_guard import added_numbers
from berb.llm.registry import TASK_PROFILES
from berb.pipeline.stage_impls._review import (
    _execute_paper_revision,
    _execute_peer_review,
    _execute_quality_gate,
)
from berb.review.consensus import (
    LoopState,
    Reading,
    Stop,
    next_step,
    reach_consensus,
    unknown,
)
from berb.review.corrections import Edit, Proposal, correct, propose, replace_passage
from berb.review.objections import (
    Measurement,
    Objection,
    Status,
    objection_from_dict,
    read_objection,
)
from berb.review.panel import Reply

CLAIM = "The orbits start on the cantorus itself, so every crossing is isolated."
FIXED = "The orbits start near the origin, so the time includes the approach."
CITED = "Weak noise speeds transport through cantori [kandrup1998phase]."
NUMBER = "White noise shortened the median time by 20% at the larger kick."
PAPER = f"# Results\n\n{NUMBER} The rest is fine.\n\n{CLAIM}\n\n{CITED}\n"
BOTH = frozenset({"openai", "anthropic"})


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


def _objection(status: Status = Status.CONFIRMED, paper: str = PAPER, **changes: Any) -> Objection:
    found = read_objection(_raw(**changes), paper, "review_second")
    assert found is not None
    return replace(found, status=status)


def _state(*objections: Objection, **changes: Any) -> LoopState:
    return replace(LoopState(PAPER, objections, BOTH), **changes)


OPEN, UNSURE = _objection(), _objection(Status.UNDECIDED)


@pytest.mark.parametrize(
    ("state", "money", "stop"),
    [
        (_state(), True, Stop.CONVERGED),
        (_state(), False, Stop.CONVERGED),
        (_state(_objection(Status.RAISED, severity="minor")), True, Stop.CONVERGED),
        (_state(readers=frozenset({"openai"})), True, Stop.REVIEWERS_UNAVAILABLE),
        (_state(readers=frozenset({"openai"})), False, Stop.BUDGET),
        (_state(OPEN), False, Stop.BUDGET),
        (_state(UNSURE), False, Stop.NEEDS_PERSON),
        (_state(UNSURE), True, Stop.NEEDS_PERSON),
        (_state(OPEN, for_person={OPEN.id: "a rule"}), True, Stop.NEEDS_PERSON),
        (_state(OPEN, stalled=True, round=2), True, Stop.STALLED),
        (_state(OPEN, round=2), True, Stop.ROUND_LIMIT),
        (_state(OPEN, round=1), True, None),
        (_state(wishes={"code-1": "x"}), True, None),
    ],
)
def test_the_reason_to_stop(state: LoopState, money: bool, stop: Stop | None) -> None:
    assert next_step(state, max_rounds=2, money=money) is stop


def test_a_comment_survives_being_saved() -> None:
    measured = replace(OPEN, measurement=Measurement("20%", "percent", "t", ("a", "b")))
    for objection in (OPEN, measured):
        saved = json.loads(json.dumps(asdict(objection) | {"answers": []}))
        assert objection_from_dict(saved) == objection


def test_only_a_passage_that_occurs_once_is_replaced() -> None:
    wrapped = PAPER.replace("itself, so", "itself,\nso")
    assert FIXED in (replace_passage(wrapped, Edit(CLAIM, FIXED)) or "")
    assert replace_passage(PAPER + CLAIM, Edit(CLAIM, FIXED)) is None
    assert replace_passage(PAPER, Edit("not there", FIXED)) is None
    assert replace_passage(PAPER, Edit("", FIXED)) is None


def test_one_bad_edit_is_undone_alone() -> None:
    other = _objection(passage=CITED, claim="wrong source")
    proposals = {
        OPEN.id: Proposal("edit", edits=(Edit(CLAIM, FIXED),)),
        other.id: Proposal("edit", edits=(Edit(CITED, "Weak noise speeds transport."),)),
        "empty": Proposal("edit"),
        "p": Proposal("person", "a rule"),
    }

    def guard(before: str, after: str, objection: Objection | None) -> str:
        return "it lost a citation" if "kandrup" not in after else ""

    done = correct(PAPER, proposals, {o.id: o for o in (OPEN, other)}, guard)
    assert FIXED in done.paper and CITED in done.paper
    assert done.answered == {OPEN.id}
    assert set(done.refused) == {other.id, "empty"}


@pytest.mark.parametrize(
    ("after", "added"),
    [
        ("It took 20% less.", []),
        ("It took 0.35 of the time.", []),
        ("It took 35.1% of the time.", []),
        ("It took 36% of the time.", ["36%"]),
        ("It took 1,824 steps.", []),
        ("It took 1,900 steps [miller2031map].", ["1900"]),
    ],
)
def test_a_new_number_needs_a_measured_value_that_rounds_to_it(
    after: str, added: list[str]
) -> None:
    assert added_numbers("It took 20% less.", after, '{"t": 0.35123, "n": 1824.4}') == added


def test_the_author_sees_every_point_and_cannot_answer_others() -> None:
    prompts: list[str] = []
    answers = [
        {"id": OPEN.id, "action": "edit", "edits": [{"passage": CLAIM, "text": FIXED}, {"x": 1}]},
        {"id": "code-1", "action": "delete"},
        {"id": "stranger", "action": "edit"},
    ]

    def ask(prompt: str) -> Reply:
        prompts.append(prompt)
        return Reply(json.dumps({"answers": answers}), "anthropic/x")

    found = propose(
        PAPER,
        "t = 80",
        ask,
        confirmed=[OPEN],
        wishes={"code-1": "the abstract is wrong"},
        evidence={OPEN.id: "start = 0"},
        refused={OPEN.id: "it lost a citation"},
    )
    assert found == {OPEN.id: Proposal("edit", "", (Edit(CLAIM, FIXED),))}
    for text in ("the abstract is wrong", "start = 0", "it lost a citation", OPEN.claim):
        assert text in prompts[0]


def test_a_known_comment_is_not_raised_twice_but_a_failed_correction_is() -> None:
    again = _objection(Status.RAISED)
    for status in (Status.REJECTED, Status.UNDECIDED, Status.CONFIRMED):
        assert unknown([again], [_objection(status)]) == []
    assert unknown([again], [_objection(Status.RESOLVED)]) == [again]


def _loop(state: LoopState, proposals: list[dict[str, Proposal]], **changes: Any) -> Any:
    """Runs with the given answers of the author, one for each round."""
    events: list[dict[str, Any]] = []
    answers = iter(proposals)
    parts: dict[str, Any] = {
        "propose": lambda *_: next(answers),
        "guard": lambda *_: "",
        "read": lambda _: Reading(BOTH, ()),
        "check": lambda _, new: [o.moved_to(Status.CONFIRMED) for o in new],
        "has_money": lambda: True,
        "record": events.append,
        "max_rounds": 2,
    } | changes
    return reach_consensus(state, **parts), events


EDIT = {OPEN.id: Proposal("edit", edits=(Edit(CLAIM, FIXED),))}


def test_a_correction_that_nobody_objects_to_ends_in_agreement() -> None:
    result, events = _loop(_state(OPEN), [EDIT])
    assert result.stop is Stop.CONVERGED and FIXED in result.state.paper
    assert [o.status for o in result.state.objections] == [Status.RESOLVED]
    assert events[-1] == {"stop": "converged", "rounds": 1, "open": []}


def test_a_comment_that_comes_back_keeps_the_loop_open() -> None:
    def read(state: LoopState) -> Reading:
        passage = re.search(r"The orbits start.*", state.paper)
        assert passage is not None
        return Reading(BOTH, (_objection(Status.RAISED, state.paper, passage=passage[0]),))

    second = "The orbits start near the origin. The approach is not separated."
    back = replace(_objection(paper=FIXED, passage=FIXED), status=Status.CONFIRMED)
    answers = [EDIT, {back.id: Proposal("edit", edits=(Edit(FIXED, second),))}]
    result, _ = _loop(_state(OPEN), answers, read=read)
    assert result.stop is Stop.ROUND_LIMIT and second in result.state.paper
    assert len(result.state.open) == 1


def test_other_ends_are_not_agreement() -> None:
    assert _loop(_state(OPEN), [{}])[0].stop is Stop.STALLED
    refused = _loop(_state(OPEN), [EDIT], guard=lambda *_: "no")[0]
    assert refused.stop is Stop.STALLED and refused.state.paper == PAPER
    handed = _loop(_state(OPEN), [{OPEN.id: Proposal("person", "a fixed rule")}])[0]
    assert handed.stop is Stop.NEEDS_PERSON and handed.state.for_person[OPEN.id]
    one = _loop(_state(OPEN), [EDIT], read=lambda _: Reading(frozenset({"openai"}), ()))[0]
    assert one.stop is Stop.REVIEWERS_UNAVAILABLE


def _config(tmp_path: Path, **refinement: Any) -> RCConfig:
    data = {
        "project": {"name": "review", "mode": "docs-first"},
        "research": {"topic": "Transport in the Chirikov standard map", "domains": ["physics"]},
        "runtime": {"timezone": "UTC"},
        "notifications": {"channel": "console"},
        "knowledge_base": {"backend": "markdown", "root": str(tmp_path / "kb")},
        "openclaw_bridge": {},
        "llm": {"provider": "openrouter", "base_url": "http://x", "api_key_env": "X"},
        "models": {"by_stage": True},
        "writing": {"refinement": {"enabled": True, "strategy": "objections"} | refinement},
    }
    return RCConfig.from_dict(data, project_root=tmp_path, check_paths=False)


class _LLM:
    """One critic finds the fault of the draft, a check confirms it, the author corrects it."""

    def __init__(self, text: str = FIXED) -> None:
        self.text = text
        self.tasks: list[str | None] = []

    def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> SimpleNamespace:
        task, prompt = kwargs.get("task"), messages[-1]["content"]
        self.tasks.append(task)
        reply: dict[str, Any] = {"objections": [], "faults": []}
        if "Answer one question" in prompt:
            right = re.search(r"^([AB]): Near the origin", prompt, re.MULTILINE)
            assert right is not None
            reply = {"answer": right[1], "quote": "start = (0.0, 0.0)  # every orbit"}
        elif task == "writing":
            edits = [{"passage": CLAIM, "text": self.text}]
            reply = {"answers": [{"id": OPEN.id, "action": "edit", "edits": edits}]}
        elif task == "review_second" and CLAIM in prompt:
            reply = {"objections": [_raw()]}
        model = TASK_PROFILES[task].primary if task else "m"
        return SimpleNamespace(content=json.dumps(reply), model=model)


def _prepare(tmp_path: Path, config: RCConfig, llm: _LLM) -> Path:
    summary = {"condition_summaries": {"white": {"metrics": {"t": 80.0}}}}
    for name, text in {
        "stage-17/paper_draft.md": PAPER,
        "stage-13/experiment_final/main.jl": "start = (0.0, 0.0)  # every orbit\n",
        "stage-14/experiment_summary.json": json.dumps(summary),
        "stage-18/.keep": "",
        "stage-19/.keep": "",
    }.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text, encoding="utf-8")
    _execute_peer_review(tmp_path / "stage-18", tmp_path, config, AdapterBundle(), llm=llm)  # type: ignore[arg-type]
    return tmp_path / "stage-19"


def test_stages_18_to_20_correct_the_fault_and_report_agreement(tmp_path: Path) -> None:
    config, llm = _config(tmp_path), _LLM()
    stage = _prepare(tmp_path, config, llm)
    assert None not in llm.tasks  # the comments replace the single review
    result = _execute_paper_revision(stage, tmp_path, config, AdapterBundle(), llm=llm)  # type: ignore[arg-type]
    paper = (stage / "paper_revised.md").read_text(encoding="utf-8")
    assert FIXED in paper and CLAIM not in paper and CITED in paper
    assert {"open_points.md", "open_points.json", "review_log.jsonl"} <= set(result.artifacts)
    assert json.loads((stage / "open_points.json").read_text("utf-8"))["stop"] == "converged"

    # A stage that starts again asks nothing that it has asked before.
    paid = len(llm.tasks)
    _execute_paper_revision(stage, tmp_path, config, AdapterBundle(), llm=llm)  # type: ignore[arg-type]
    assert [t for t in llm.tasks[paid:] if t] == []
    assert (stage / "paper_revised.md").read_text(encoding="utf-8") == paper

    gate = tmp_path / "stage-20"
    gate.mkdir()
    _execute_quality_gate(gate, tmp_path, config, AdapterBundle())
    report = json.loads((gate / "quality_report.json").read_text(encoding="utf-8"))
    assert report["review_loop"]["stop"] == "converged"


def test_an_invented_number_is_undone_and_the_point_stays_open(tmp_path: Path) -> None:
    config, llm = _config(tmp_path), _LLM("The orbits need 4321 iterates from the origin.")
    stage = _prepare(tmp_path, config, llm)
    _execute_paper_revision(stage, tmp_path, config, AdapterBundle(), llm=llm)  # type: ignore[arg-type]
    assert CLAIM in (stage / "paper_revised.md").read_text(encoding="utf-8")
    left = json.loads((stage / "open_points.json").read_text(encoding="utf-8"))
    assert left["stop"] == "stalled" and "4321" in left["open"][0]["why"]


def test_the_loops_own_limit_is_kept(tmp_path: Path) -> None:
    config, llm = _config(tmp_path, max_cost_usd=0.01), _LLM()
    stage = _prepare(tmp_path, config, llm)
    llm.tasks.clear()
    _execute_paper_revision(stage, tmp_path, config, AdapterBundle(), llm=llm)  # type: ignore[arg-type]
    assert [t for t in llm.tasks if t] == []
    assert "not agreement" in (stage / "open_points.md").read_text(encoding="utf-8")
    assert json.loads((stage / "open_points.json").read_text("utf-8"))["stop"] == "budget"
