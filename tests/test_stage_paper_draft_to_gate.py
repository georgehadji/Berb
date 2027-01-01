"""Stages 17 to 20: no text is lost or invented, and reviewers see what was measured."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from berb.adapters import AdapterBundle
from berb.llm.client import LLMResponse
from berb.pipeline import executor as rc_executor
from berb.pipeline.stages import Stage, StageStatus
from berb.review.ensemble import AutomatedReviewerEnsemble
from tests.test_experiment_results_flow import _config, _run, _stage
from tests.test_paper_results_flow import _analysed, _writer_prompt

PART1 = "## Title\n\nT\n\n## Abstract\n\nA.\n\n## Introduction\n\nI.\n\n## Related Work\n\nR."
PART2 = "## Method\n\nOur method.\n\n## Experiments\n\nOur setup."
PART3 = "## Results\n\nFinal results.\n\n## Discussion\n\nD.\n\n## Limitations\n\nL.\n\n## Conclusion\n\nThe end."

SEEDS = "\n".join(
    f"condition={cond} seed={seed} accuracy: {value + seed / 1000:.3f}"
    for cond, value in (("baseline", 0.8), ("proposed", 0.9))
    for seed in range(3)
)


class ScriptedLLM:
    """Gives the answers in turn, repeating the last; raises an answer that is an exception."""

    config = SimpleNamespace(base_url="http://localhost:1/v1", api_key="test")

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.calls: list[str] = []

    def chat(self, messages: list[dict[str, str]], **kwargs: Any) -> LLMResponse:
        self.calls.append(f"{kwargs.get('cached_prefix') or ''}\n{messages[-1]['content']}")
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return (
            answer if isinstance(answer, LLMResponse) else LLMResponse(content=answer, model="fake")
        )


def _cut(text: str) -> LLMResponse:
    return LLMResponse(content=text, model="fake", finish_reason="length", truncated=True)


@pytest.fixture()
def run_dir(tmp_path: Path) -> Path:
    path = tmp_path / "run"
    path.mkdir()
    return path


def _draft(run_dir: Path, tmp_path: Path, *answers: Any) -> tuple[Any, str]:
    cfg = _analysed(run_dir, tmp_path, SEEDS)
    (_stage(run_dir, 16) / "outline.md").write_text("# Outline", encoding="utf-8")
    llm = ScriptedLLM(*answers)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("berb.pipeline.executor.create_llm_client", lambda *_a, **_k: llm)
        result = rc_executor.execute_stage(
            Stage.PAPER_DRAFT, run_dir=run_dir, run_id="t", config=cfg, adapters=AdapterBundle()
        )
    path = run_dir / "stage-17" / "paper_draft.md"
    return result, path.read_text(encoding="utf-8") if path.exists() else ""


# --- Stage 17 ---


def test_a_references_list_in_the_first_part_does_not_remove_the_rest(
    tmp_path: Path, run_dir: Path
) -> None:
    part1 = PART1 + "\n\n## References\n\n[1] Invented, 2023."
    result, draft = _draft(run_dir, tmp_path, part1, PART2, PART3)
    assert result.status is StageStatus.DONE
    assert "Invented, 2023" not in draft
    assert "Our method." in draft
    assert "The end." in draft


@pytest.mark.parametrize("failing", [0, 1, 2])
def test_a_part_the_model_could_not_write_is_not_invented(
    tmp_path: Path, run_dir: Path, failing: int
) -> None:
    answers: list[Any] = [PART1, PART2, PART3]
    answers[failing:] = [RuntimeError("All models failed")]
    result, draft = _draft(run_dir, tmp_path, *answers)
    assert result.status is StageStatus.FAILED
    assert "All models failed" in str(result.error)
    assert draft == ""


def test_a_part_cut_at_the_token_limit_is_written_again(tmp_path: Path, run_dir: Path) -> None:
    result, draft = _draft(run_dir, tmp_path, PART1, PART2, _cut("## Results\n\nFinal resu"), PART3)
    assert result.status is StageStatus.DONE
    assert "The end." in draft


def test_a_part_that_is_always_cut_fails_the_stage(tmp_path: Path, run_dir: Path) -> None:
    result, _ = _draft(run_dir, tmp_path, PART1, PART2, _cut("## Results\n\nFinal resu"))
    assert result.status is StageStatus.FAILED


def test_a_section_two_parts_wrote_appears_once(tmp_path: Path, run_dir: Path) -> None:
    early = PART2 + "\n\n## Results\n\nEarly results.\n\n## Conclusion\n\nEarly end."
    late = "## Method\n\nOther method.\n\n" + PART3.replace("## Results", "## **Results**")
    _, draft = _draft(run_dir, tmp_path, PART1, early, late)
    assert "Our method." in draft
    assert "Other method." not in draft
    assert "Final results." in draft
    assert "Early results." not in draft
    assert draft.count("## Conclusion") == 1


def test_code_and_different_sections_are_not_taken_for_repeats() -> None:
    from berb.pipeline.stage_impls._paper_writing import _drop_repeated_sections

    part = (
        "## Method\n\n```python\n## step\na()\n## step\nb()\n```\n\n"
        "## Method Details\n\nMore.\n\n## Experiments and Results\n\nR."
    )
    assert _drop_repeated_sections([PART1, part, PART3]) == [PART1, part, PART3]


def test_a_repeated_section_goes_with_its_subsections() -> None:
    from berb.pipeline.stage_impls._paper_writing import _drop_repeated_sections

    early = PART1 + "\n\n## Method\n\n### Details\n\nEarly."
    method = "# Method\n\n## 3.1 Details\n\nFull.\n\n# Experiments\n\nE."
    parts = _drop_repeated_sections([early, method, PART3])
    assert parts == [PART1 + "\n\n", method, PART3]


def test_a_code_comment_is_not_taken_for_a_heading() -> None:
    from berb.pipeline.stage_impls._paper_writing import _drop_repeated_sections

    method = (
        "## Method\n\n```python\nfit()\n# Results\nshow()\n```\n\nText.\n\n## Experiments\n\nE."
    )
    parts = [PART1, method, PART3]
    assert _drop_repeated_sections(parts) == parts


def test_an_appendix_after_the_references_is_kept(tmp_path: Path, run_dir: Path) -> None:
    part3 = PART3 + "\n\n## References\n\n[1] Invented.\n\n## Appendix\n\nExtra table."
    _, draft = _draft(run_dir, tmp_path, PART1, PART2, part3)
    assert "Invented" not in draft
    assert "Extra table." in draft


@pytest.mark.parametrize(
    ("sentence", "missing"),
    [
        ("Every baseline finished; no bootstrap interval crosses zero.", False),
        ("No baseline beats the proposed method.", False),
        ("No random seed failed for any baseline.", False),
        ("There is no baseline in these results.", True),
        ("No BO run finished, so that baseline is absent.", True),
    ],
)
def test_baselines_are_called_missing_only_when_they_are(
    tmp_path: Path, run_dir: Path, sentence: str, missing: bool
) -> None:
    cfg = _analysed(run_dir, tmp_path, SEEDS)
    (run_dir / "stage-14" / "analysis.md").write_text(sentence, encoding="utf-8")
    (run_dir / "analysis_best.md").write_text(sentence, encoding="utf-8")
    prompt = _writer_prompt(run_dir, cfg)
    assert ("Baselines appear to be missing" in prompt) is missing


def _ablations(*values: float) -> str:
    rows = [("baseline", 0.9), *((f"ablation_{i}", v) for i, v in enumerate(values))]
    return "\n".join(
        f"condition={cond} seed={seed} accuracy: {value + seed / 1000:.3f}"
        for cond, value in rows
        for seed in range(3)
    )


@pytest.mark.parametrize(
    ("values", "broken"), [((0.9, 0.6, 0.5, 0.4), False), ((0.9, 0.9, 0.9, 0.4), True)]
)
def test_one_weak_ablation_does_not_condemn_the_design(
    tmp_path: Path, run_dir: Path, values: tuple[float, ...], broken: bool
) -> None:
    cfg = _analysed(run_dir, tmp_path, _ablations(*values))
    llm = ScriptedLLM("## Decision\nPROCEED")
    _run(run_dir, cfg, 15, llm)
    assert ("Choose REFINE" in llm.calls[0]) is broken
    assert ("ablation design is likely broken" in _writer_prompt(run_dir, cfg)) is broken


# --- Stages 18 and 19 ---


def test_reviewers_are_shown_the_reported_run(tmp_path: Path, run_dir: Path) -> None:
    cfg = _analysed(run_dir, tmp_path, SEEDS)
    first = {"status": "failed", "metrics": {}, "timed_out": True, "elapsed_sec": 300}
    (run_dir / "stage-12" / "runs" / "run-1.json").write_text(json.dumps(first), encoding="utf-8")
    (_stage(run_dir, 17) / "paper_draft.md").write_text("# T\n\nThree seeds.", encoding="utf-8")
    llm = ScriptedLLM("Reviews")
    rc_executor._execute_peer_review(_stage(run_dir, 18), run_dir, cfg, AdapterBundle(), llm=llm)
    evidence = llm.calls[0].partition("## Actual Experiment Evidence")[2]
    assert '"metrics": {}' not in evidence
    assert '"accuracy_mean": 0.901' in evidence
    assert '"n_seeds": 3' in evidence


def test_a_revision_cut_at_the_token_limit_is_not_used(tmp_path: Path, run_dir: Path) -> None:
    cfg = _analysed(run_dir, tmp_path, SEEDS)
    draft = "# T\n\n## Results\n\n" + "word " * 1000 + "\n\n## Conclusion\n\nThe end."
    (_stage(run_dir, 17) / "paper_draft.md").write_text(draft, encoding="utf-8")
    (_stage(run_dir, 18) / "reviews.md").write_text("Improve it.", encoding="utf-8")
    llm = ScriptedLLM(_cut("# T\n\n## Results\n\n" + "word " * 950))
    rc_executor._execute_paper_revision(_stage(run_dir, 19), run_dir, cfg, AdapterBundle(), llm=llm)
    assert "The end." in (run_dir / "stage-19" / "paper_revised.md").read_text(encoding="utf-8")


# --- Stage 20 ---


def _gate(run_dir: Path, cfg: Any, paper: str, score: Any) -> tuple[Any, ScriptedLLM, dict]:
    (_stage(run_dir, 19) / "paper_revised.md").write_text(paper, encoding="utf-8")
    llm = ScriptedLLM(json.dumps({"score_1_to_10": score, "verdict": "accept"}))
    result = rc_executor._execute_quality_gate(
        _stage(run_dir, 20), run_dir, cfg, AdapterBundle(), llm=llm
    )
    report = json.loads((run_dir / "stage-20" / "quality_report.json").read_text(encoding="utf-8"))
    return result, llm, report


def test_every_reviewer_sees_the_end_of_a_long_paper(tmp_path: Path, run_dir: Path) -> None:
    cfg = _analysed(run_dir, tmp_path, SEEDS)
    paper = "# T\n\n## Results\n\n" + "word " * 11_000 + "\n\n## Conclusion\n\nThe end."
    _, llm, _ = _gate(run_dir, cfg, paper, 8)
    readers = [call for call in llm.calls if "word word word" in call]
    assert len(readers) == 1 + len(AutomatedReviewerEnsemble()._personas)  # the gate and reviewers
    assert all("The end." in call for call in readers)


@pytest.mark.parametrize("score", [8, "8", "8.0"])
def test_a_failed_experiment_caps_the_score(tmp_path: Path, run_dir: Path, score: Any) -> None:
    summary = {"metrics_summary": {}, "best_run": {"status": "failed", "metrics": {}}}
    (_stage(run_dir, 14) / "experiment_summary.json").write_text(
        json.dumps(summary), encoding="utf-8"
    )
    cfg = _config(tmp_path)
    result, _, report = _gate(run_dir, cfg, "# T\n\nWe prove it.", score)
    assert report["score_1_to_10"] == 3.0
    assert result.decision == "degraded" or result.status is StageStatus.FAILED


_SCORES = ("novelty", "significance", "technical_quality", "experimental_rigor", "clarity")


@pytest.mark.parametrize(
    "change",
    [
        {"decision": "Weak Accept"},
        {"decision": "strong-reject"},
        {"scores": {**dict.fromkeys(_SCORES, 7), "novelty": "7.5"}},
        {"scores": {**dict.fromkeys(_SCORES, 7), "ethics": 9}},
    ],
)
def test_a_review_is_kept_however_its_decision_is_written(change: dict[str, Any]) -> None:
    ensemble = AutomatedReviewerEnsemble()
    reply = {"scores": dict.fromkeys(_SCORES, 7), "decision": "accept", "overall_score": 7}
    review = ensemble._parse_review_content(ensemble._personas[0], json.dumps({**reply, **change}))
    assert review.available
    assert review.overall_score == 7
