"""Stages 18-19 with writing.refinement enabled (PaperOrchestra PR2).

The ensemble is replaced by a canned ``review_text`` so no network or ensemble
LLM call happens; the revision LLM is a tiny fake.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from berb.adapters import AdapterBundle
from berb.config import RCConfig
from berb.pipeline import executor as rc_executor
from berb.pipeline.stage_impls import _refinement as ref
from berb.pipeline.stages import StageStatus
from berb.review.ensemble import Decision, Review, ReviewDimension
from berb.review.refinement import ScoreCard

_BASE: dict[str, Any] = {
    "project": {"name": "rc-test", "mode": "docs-first"},
    "research": {"topic": "t", "domains": ["ml"]},
    "runtime": {"timezone": "UTC"},
    "notifications": {"channel": "local"},
    "openclaw_bridge": {"use_memory": True, "use_message": True},
    "llm": {
        "provider": "openai-compatible",
        "base_url": "http://localhost:1234/v1",
        "api_key_env": "RC_TEST_KEY",
        "primary_model": "fake-model",
    },
    "security": {"hitl_required_stages": [5, 9, 20]},
    "experiment": {"mode": "sandbox"},
    "writing": {"refinement": {"enabled": True, "max_rounds": 2}},
}
DRAFT = "# Paper\n\nAccuracy improved by 62% [he2016deep] on the benchmark."
GOOD = DRAFT + " We also add an ablation [he2016deep]."
DROPS_CITE = "# Paper\n\nAccuracy improved by 62% on the benchmark."


def _config(tmp_path: Path, enabled: bool = True) -> RCConfig:
    data = json.loads(json.dumps(_BASE))
    data["writing"]["refinement"]["enabled"] = enabled
    data["knowledge_base"] = {"backend": "markdown", "root": str(tmp_path / "kb")}
    return RCConfig.from_dict(data, project_root=tmp_path, check_paths=False, check_security=False)


class _LLM:
    """Returns the queued revisions in order, then repeats the last one."""

    def __init__(self, *texts: str) -> None:
        self.texts = list(texts)
        self.calls = 0

    def chat(self, messages: list[dict[str, str]], **kwargs: object) -> Any:
        from berb.llm.client import LLMResponse

        text = self.texts[min(self.calls, len(self.texts) - 1)]
        self.calls += 1
        return LLMResponse(content=text, model="fake-model")


def _card(overall: float) -> ScoreCard:
    return ScoreCard(overall=overall, dimensions={ReviewDimension.NOVELTY: overall}, n_real=3)


def _review() -> Review:
    return Review(
        reviewer_id="reviewer_1",
        reviewer_name="R1",
        scores={ReviewDimension.NOVELTY: 5},
        overall_score=5.0,
        decision=Decision.WEAK_ACCEPT,
        strengths=[],
        weaknesses=["Method unclear"],
        questions_for_authors=["Why?"],
        confidence=3,
        detailed_feedback="",
    )


@pytest.fixture()
def run_dir(tmp_path: Path) -> Path:
    d = tmp_path / "run"
    (d / "stage-17").mkdir(parents=True)
    (d / "stage-17" / "paper_draft.md").write_text(DRAFT, encoding="utf-8")
    (d / "stage-17" / "references.bib").write_text(
        "@article{he2016deep, title={Deep}, author={He}, year={2016}}\n", encoding="utf-8"
    )
    (d / "stage-18").mkdir()
    (d / "stage-18" / "reviews.md").write_text("Clarify the method.", encoding="utf-8")
    (d / "stage-18" / "reviews.json").write_text(
        ref.reviews_to_json(_card(5.0), [_review()]), encoding="utf-8"
    )
    return d


def _stage19(run_dir: Path, tmp_path: Path, llm: _LLM, scores: list[float], monkeypatch):
    it = iter(scores)
    monkeypatch.setattr(
        ref, "review_text", lambda ens, text, src: (_card(next(it)), [_review()], None)
    )
    monkeypatch.setattr(ref, "build_ensemble", lambda llm, rcfg, topic: object())
    sd = run_dir / "stage-19"
    sd.mkdir(exist_ok=True)
    result = rc_executor._execute_paper_revision(
        sd, run_dir, _config(tmp_path), AdapterBundle(), llm=llm
    )
    return result, sd


def test_loop_personas_validation(tmp_path: Path) -> None:
    from berb.config import validate_config

    def errors(personas: object) -> list[str]:
        data = json.loads(json.dumps(_BASE))
        data["writing"]["refinement"]["loop_personas"] = personas
        data["knowledge_base"] = {"backend": "markdown", "root": "kb"}
        return list(validate_config(data, check_paths=False, check_security=False).errors)

    assert errors(["reviewer_1", "reviewer_3"]) == []
    assert errors("reviewer_2") == []
    assert any("reviewer_9" in e for e in errors(["reviewer_1", "reviewer_9"]))
    assert errors([]) == ["writing.refinement.loop_personas must be a non-empty list"]

    data = json.loads(json.dumps(_BASE))
    data["writing"]["refinement"]["loop_personas"] = "reviewer_2"
    data["knowledge_base"] = {"backend": "markdown", "root": str(tmp_path / "kb")}
    cfg = RCConfig.from_dict(data, project_root=tmp_path, check_paths=False, check_security=False)
    assert cfg.writing.refinement.loop_personas == ("reviewer_2",)


def test_refinement_chart_plots_only_the_kept_draft(tmp_path: Path, monkeypatch) -> None:
    from berb.experiment import visualize

    rounds = [
        {"outcome": "accepted_improved", "after": {"overall": 6.5}},
        {"outcome": "rejected_worse", "after": {"overall": 5.0}},
        {"outcome": "rejected_integrity", "after": None},
    ]
    (tmp_path / "stage-19").mkdir()
    (tmp_path / "stage-19" / "revision_log.json").write_text(
        json.dumps({"baseline": {"overall": 6.0}, "rounds": rounds}), encoding="utf-8"
    )
    seen: dict[str, Any] = {}

    def fake_plot(scores, path, **kw):
        seen.update(scores=scores, **kw)

    monkeypatch.setattr(visualize, "plot_iteration_scores", fake_plot)
    # CI installs [dev] without matplotlib; the plotter is faked, so force the guard open.
    monkeypatch.setattr(visualize, "HAS_MATPLOTLIB", True)
    visualize.generate_all_charts(tmp_path, tmp_path / "charts")
    assert seen["scores"] == [6.0, 6.5] and seen["threshold"] is None


def test_reviews_json_round_trip() -> None:
    parsed = ref.reviews_from_json(ref.reviews_to_json(_card(6.0), [_review()]))
    assert parsed is not None
    card, reviews = parsed
    assert card.overall == 6.0 and reviews[0].weaknesses == ["Method unclear"]
    assert reviews[0].scores[ReviewDimension.NOVELTY] == 5


def test_reviews_from_json_rejects_garbage() -> None:
    assert ref.reviews_from_json("not json") is None
    assert ref.reviews_from_json("{}") is None


def test_improving_revision_is_kept_and_logged(run_dir, tmp_path, monkeypatch) -> None:
    result, sd = _stage19(run_dir, tmp_path, _LLM(GOOD), [6.5, 6.5], monkeypatch)
    assert result.status is StageStatus.DONE
    assert "ablation" in (sd / "paper_revised.md").read_text(encoding="utf-8")
    log = json.loads((sd / "revision_log.json").read_text(encoding="utf-8"))
    assert log["rounds"][0]["outcome"] == "accepted_improved"


def test_worse_revision_is_reverted(run_dir, tmp_path, monkeypatch) -> None:
    _, sd = _stage19(run_dir, tmp_path, _LLM(GOOD), [3.0], monkeypatch)
    assert (sd / "paper_revised.md").read_text(encoding="utf-8").strip() == DRAFT


def test_dropped_citation_is_vetoed_even_if_score_rises(run_dir, tmp_path, monkeypatch) -> None:
    _, sd = _stage19(run_dir, tmp_path, _LLM(DROPS_CITE), [9.0, 9.0], monkeypatch)
    assert "[he2016deep]" in (sd / "paper_revised.md").read_text(encoding="utf-8")
    log = json.loads((sd / "revision_log.json").read_text(encoding="utf-8"))
    assert {r["outcome"] for r in log["rounds"]} == {"rejected_integrity"}


def test_dropped_citation_is_named_in_the_next_round(run_dir, tmp_path, monkeypatch) -> None:
    class Recorder(_LLM):
        prompts: list[str] = []

        def chat(self, messages, **kwargs):
            self.prompts.append(messages[-1]["content"])
            return super().chat(messages, **kwargs)

    llm = Recorder(DROPS_CITE, GOOD)
    _, sd = _stage19(run_dir, tmp_path, llm, [6.5], monkeypatch)
    log = json.loads((sd / "revision_log.json").read_text(encoding="utf-8"))
    outcomes = [r["outcome"] for r in log["rounds"]]
    assert outcomes == ["rejected_integrity", "accepted_improved"]
    assert "must still appear in the revised paper: [he2016deep]" in llm.prompts[0]
    assert "REJECTED because it dropped" not in llm.prompts[0]
    assert "REJECTED because it dropped: [he2016deep]" in llm.prompts[1]


def test_rereviews_see_the_same_evidence_as_the_baseline(run_dir, tmp_path, monkeypatch) -> None:
    from berb.pipeline.stage_impls import _review

    seen: list[str] = []

    def fake_review(ens, text, src):
        seen.append(text)
        return _card(6.5), [_review()], None

    monkeypatch.setattr(_review, "_collect_experiment_evidence", lambda rd: "\n\nEVIDENCE")
    monkeypatch.setattr(ref, "review_text", fake_review)
    monkeypatch.setattr(ref, "build_ensemble", lambda llm, rcfg, topic: object())
    sd = run_dir / "stage-19"
    sd.mkdir()
    rc_executor._execute_paper_revision(
        sd, run_dir, _config(tmp_path), AdapterBundle(), llm=_LLM(GOOD)
    )
    assert seen and all(t.endswith("EVIDENCE") for t in seen)
    assert "EVIDENCE" not in (sd / "paper_revised.md").read_text(encoding="utf-8")


def test_disabled_flag_writes_no_log(run_dir, tmp_path) -> None:
    sd = run_dir / "stage-19"
    sd.mkdir()
    rc_executor._execute_paper_revision(
        sd, run_dir, _config(tmp_path, enabled=False), AdapterBundle(), llm=_LLM(GOOD)
    )
    assert not (sd / "revision_log.json").exists()


def test_stage18_enabled_writes_reviews_json(tmp_path, monkeypatch) -> None:
    run = tmp_path / "run"
    (run / "stage-17").mkdir(parents=True)
    (run / "stage-17" / "paper_draft.md").write_text(DRAFT, encoding="utf-8")

    class _Ens:
        def generate_review_report(self, revs, meta) -> str:
            return "# Automated Peer Review Report"

    monkeypatch.setattr(ref, "build_ensemble", lambda llm, rcfg, topic: _Ens())
    monkeypatch.setattr(ref, "review_text", lambda e, t, s: (_card(6.0), [_review()], None))
    sd = run / "stage-18"
    sd.mkdir()
    result = rc_executor._execute_peer_review(
        sd, run, _config(tmp_path), AdapterBundle(), llm=_LLM("unused")
    )
    assert result.artifacts == ("reviews.md", "reviews.json")
    assert (sd / "reviews.md").read_text(encoding="utf-8").startswith("# Automated")
    assert ref.reviews_from_json((sd / "reviews.json").read_text(encoding="utf-8")) is not None
