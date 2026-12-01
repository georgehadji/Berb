"""PaperOrchestra PR5: structured outline (stage 16 -> 17)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from berb.adapters import AdapterBundle
from berb.config import RCConfig
from berb.integrity.findings import CheckId
from berb.llm.client import LLMResponse
from berb.pipeline.stage_impls import _paper_writing as pw
from berb.prompts import SECTION_WORD_TARGETS, PromptManager
from berb.writing.paper_plan import (
    FigureRef,
    PaperPlan,
    call_slices,
    canonical_heading,
    validate_plan,
    word_targets,
)

PLAN: dict[str, Any] = {
    "title_candidates": ["ResX: Residual Things"],
    "sections": [
        {"heading": "Introduction", "goal": "Motivate", "bullets": ["gap"]},
        {"heading": "Related Work", "goal": "Position"},
        {
            "heading": "3. Methodology",
            "goal": "Define ResX",
            "citation_hints": [
                {"kind": "method", "name": "ResNet", "description": "paper introducing ResNet"}
            ],
            "target_words": 1200,
        },
        {"heading": "Ablations", "goal": "Unmatched: follows Methodology"},
        {"heading": "Results", "figure_ids": ["fig_main", "fig_ghost"], "table_ids": ["t1"]},
        {"heading": "Conclusion", "target_words": 99999},
    ],
    "related_work": [{"name": "Residual nets", "bridge_to_ours": "we add X"}],
    "unknown_key": "ignored",
}
FIGS = {"fig_main": FigureRef("fig_main", "main.png", "Main", "Accuracy vs depth")}


def _plan() -> PaperPlan:
    return PaperPlan.model_validate(PLAN)


def test_schema_round_trip_ignores_extra_keys() -> None:
    plan = _plan()
    assert PaperPlan.model_validate_json(plan.model_dump_json()) == plan
    with pytest.raises(ValueError):
        PaperPlan.model_validate({"sections": []})  # at least one section


def test_render_markdown_golden() -> None:
    plan = PaperPlan.model_validate(
        {
            "title_candidates": ["A: B"],
            "sections": [
                {
                    "heading": "Results",
                    "goal": "Show it",
                    "bullets": ["b1"],
                    "figure_ids": ["f1"],
                    "citation_hints": [{"kind": "dataset", "name": "CIFAR", "year_hint": 2009}],
                    "target_words": 700,
                }
            ],
            "related_work": [{"name": "C1", "limitation_hypothesis": "slow"}],
        }
    )
    assert plan.render_markdown() == (
        "## Title Candidates\n1. A: B\n\n"
        "## Results\nGoal: Show it\n- b1\nFigures: f1\n"
        "Cite if listed in AVAILABLE REFERENCES (dataset): CIFAR (2009); "
        "otherwise mention it without a citation\n"
        "Target length: ~700 words\n\n"
        "## Related Work Clusters\n\n### C1\nLimitation: slow"
    )


def test_canonical_heading() -> None:
    assert canonical_heading("3. Methodology") == "method"
    assert canonical_heading("  Related   Work: ") == "related work"
    assert canonical_heading("Ablations") == "ablations"


def test_call_slices_group_sections_and_embed_figures() -> None:
    plan, _ = validate_plan(_plan(), FIGS, SECTION_WORD_TARGETS)
    one, two, three = call_slices(plan, FIGS)
    assert "ResX: Residual Things" in one and "### Residual nets" in one
    assert "## Introduction" in one and "## 3. Methodology" not in one
    assert "## 3. Methodology" in two and "## Ablations" in two  # unmatched follows previous
    assert "(method): ResNet — paper introducing ResNet; otherwise mention it" in two
    assert "## Results" not in two
    assert "![Accuracy vs depth](charts/main.png)" in three
    assert "fig_ghost" not in three


def test_call_slices_offers_unassigned_and_skips_stale_figures() -> None:
    figs = {**FIGS, "fig_extra": FigureRef("fig_extra", "extra.png", "Extra")}
    plan = PaperPlan.model_validate(
        {"sections": [{"heading": "Results", "figure_ids": ["fig_main", "fig_gone"]}]}
    )
    *_, three = call_slices(plan, figs)  # unvalidated: fig_gone left stage 14
    assert "fig_gone" not in three
    assert "## Other Available Figures" in three and "charts/extra.png" in three
    none_assigned = PaperPlan.model_validate({"sections": [{"heading": "Results"}]})
    assert "Other Available Figures" not in call_slices(none_assigned, figs)[2]


def test_validate_plan_places_each_figure_once_and_bounds_custom_targets() -> None:
    plan = PaperPlan.model_validate(
        {
            "sections": [
                {"heading": "Experiments", "figure_ids": ["fig_main"]},
                {"heading": "Results", "figure_ids": ["fig_main"]},
                {"heading": "Ablations", "target_words": 20000},
                {"heading": "Analysis", "target_words": 400},
            ]
        }
    )
    cleaned, findings = validate_plan(plan, FIGS, SECTION_WORD_TARGETS)
    assert [s.figure_ids for s in cleaned.sections[:2]] == [["fig_main"], []]
    assert any(f.locator == "Results" and f.evidence == ("fig_main",) for f in findings)
    assert cleaned.sections[2].target_words is None
    assert cleaned.sections[3].target_words == 400


def test_validate_plan_findings() -> None:
    plan, findings = validate_plan(_plan(), FIGS, SECTION_WORD_TARGETS)
    by_loc = {f.locator: f for f in findings}
    assert all(f.check is CheckId.OUTLINE_PLAN for f in findings)
    assert by_loc["Results"].evidence == ("fig_ghost",)
    assert plan.sections[4].figure_ids == ["fig_main"]
    assert by_loc["Conclusion"].evidence == ("99999",)
    assert plan.sections[5].target_words is None
    assert plan.sections[2].target_words == 1200  # within range, kept
    assert "related_work" in by_loc  # a single cluster
    assert word_targets(plan) == {"method": (960, 1440)}


# --- stage 16 -----------------------------------------------------------------


class _LLM:
    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResponse:
        self.calls.append({"user": messages[-1]["content"], **kwargs})
        return LLMResponse(content=self.replies.pop(0), model="fake")


def _config(tmp_path: Path, structured: bool = True) -> RCConfig:
    data = {
        "project": {"name": "rc-test", "mode": "docs-first"},
        "research": {"topic": "t", "domains": ["ml"]},
        "runtime": {"timezone": "UTC"},
        "notifications": {"channel": "local"},
        "llm": {
            "provider": "openai-compatible",
            "base_url": "http://localhost:1234/v1",
            "api_key_env": "RC_TEST_KEY",
            "primary_model": "fake-model",
        },
        "experiment": {"mode": "sandbox"},
        "knowledge_base": {"backend": "markdown", "root": str(tmp_path / "kb")},
        "writing": {"outline": {"structured": structured}},
    }
    return RCConfig.from_dict(data, project_root=tmp_path, check_paths=False, check_security=False)


def _run(tmp_path: Path) -> tuple[Path, Path]:
    run = tmp_path / "run"
    charts = run / "stage-14" / "charts"
    charts.mkdir(parents=True)
    (charts / "main.png").write_bytes(b"png")
    stage = run / "stage-16"
    stage.mkdir()
    return run, stage


def _outline(tmp_path: Path, llm: _LLM, structured: bool = True) -> tuple[Path, Any]:
    run, stage = _run(tmp_path)
    result = pw._execute_paper_outline(
        stage,
        run,
        _config(tmp_path, structured),
        AdapterBundle(),
        llm=llm,  # type: ignore[arg-type]
    )
    return stage, result


def test_stage16_structured_writes_json_and_markdown(tmp_path: Path) -> None:
    plan = {"sections": [{"heading": "Results", "figure_ids": ["main", "nope"]}]}
    llm = _LLM(json.dumps(plan))
    stage, result = _outline(tmp_path, llm)
    assert "outline.json" in result.artifacts and "outline_findings.json" in result.artifacts
    saved = PaperPlan.model_validate_json((stage / "outline.json").read_text(encoding="utf-8"))
    assert saved.sections[0].figure_ids == ["main"]  # chart stem is the id
    assert (stage / "outline.md").read_text(encoding="utf-8").startswith("## Results")
    assert llm.calls[0]["json_mode"] is True
    assert "- main: Main" in llm.calls[0]["user"]  # figure inventory in the prompt


def test_stage16_retries_with_validation_error(tmp_path: Path) -> None:
    llm = _LLM('{"sections": []}', json.dumps({"sections": [{"heading": "Intro"}]}))
    _, result = _outline(tmp_path, llm)
    assert "failed validation" in llm.calls[1]["user"]
    assert "outline.json" in result.artifacts


def test_stage16_falls_back_to_markdown_and_clears_stale_plan(tmp_path: Path) -> None:
    run, stage = _run(tmp_path)
    (stage / "outline.json").write_text("{}", encoding="utf-8")  # from an earlier run
    llm = _LLM("not json", "[]", "# Markdown outline")
    result = pw._execute_paper_outline(
        stage,
        run,
        _config(tmp_path),
        AdapterBundle(),
        llm=llm,  # type: ignore[arg-type]
    )
    assert result.artifacts == ("outline.md",)
    assert not (stage / "outline.json").exists()
    assert (stage / "outline.md").read_text(encoding="utf-8") == "# Markdown outline"
    assert len(llm.calls) == 3


def test_stage16_empty_reply_retries_with_double_tokens(tmp_path: Path) -> None:
    llm = _LLM("", json.dumps({"sections": [{"heading": "Intro"}]}))
    _, result = _outline(tmp_path, llm)
    assert llm.calls[1]["max_tokens"] == 2 * llm.calls[0]["max_tokens"]
    assert "failed validation" not in llm.calls[1]["user"]
    assert "outline.json" in result.artifacts


def test_figure_inventory_skips_unreadable_plan(tmp_path: Path) -> None:
    run, _ = _run(tmp_path)
    (run / "stage-14" / "figure_plan.json").write_bytes(b"\xff\xfe{bad")
    assert list(pw._stage14_figure_inventory(run)) == ["main"]  # falls back to charts


def test_stage16_flag_off_makes_one_markdown_call(tmp_path: Path) -> None:
    llm = _LLM("# Outline")
    _, result = _outline(tmp_path, llm, structured=False)
    assert result.artifacts == ("outline.md",) and len(llm.calls) == 1
    assert llm.calls[0].get("json_mode") is not True


# --- stage 17 -----------------------------------------------------------------


def test_stage17_loads_plan_and_fails_open(tmp_path: Path) -> None:
    run, stage = _run(tmp_path)
    assert pw._load_outline_plan(run) is None
    (stage / "outline.json").write_text(_plan().model_dump_json(), encoding="utf-8")
    assert pw._load_outline_plan(run) == _plan()
    (stage / "outline.json").write_text('{"sections": "bad"}', encoding="utf-8")
    assert pw._load_outline_plan(run) is None


def test_stage17_each_call_gets_its_slice() -> None:
    users: list[str] = []

    class _Rec:
        def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResponse:
            users.append(messages[-1]["content"])
            return LLMResponse(content="## Section\ntext", model="fake")

    plan, _ = validate_plan(_plan(), FIGS, SECTION_WORD_TARGETS)
    pw._write_paper_sections(
        llm=_Rec(),  # type: ignore[arg-type]
        pm=PromptManager(),
        preamble="p",
        topic_constraint="",
        exp_metrics_instruction="",
        citation_instruction="",
        outline="FULL-OUTLINE",
        outline_parts=call_slices(plan, FIGS),
        plan_figures=True,
    )
    assert not any("FULL-OUTLINE" in u for u in users)
    assert "## 3. Methodology" in users[1] and "## Results" not in users[1].split("Outline:")[1]
    assert "![Accuracy vs depth](charts/main.png)" in users[2]
    assert "MUST include at least 2 figures" not in users[2]


def test_validate_draft_quality_word_target_override() -> None:
    draft = "## Method\n" + "word " * 300
    default = pw._validate_draft_quality(draft)
    assert any("Method" in d for d in default["revision_directives"])
    planned = pw._validate_draft_quality(draft, word_targets={"method": (250, 350)})
    assert not any("Method" in d for d in planned["revision_directives"])


def test_outline_config_parsing(tmp_path: Path) -> None:
    assert _config(tmp_path).writing.outline.structured
    assert not _config(tmp_path, structured=False).writing.outline.structured
