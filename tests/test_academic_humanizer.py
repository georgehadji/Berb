"""Stage 22 final text edit with the academic-humanizer skill."""

from __future__ import annotations

from pathlib import Path

import pytest

from berb.adapters import AdapterBundle
from berb.config import RCConfig, _parse_writing_config
from berb.llm.client import LLMResponse
from berb.pipeline.stage_impls._export import _execute_export_publish
from berb.writing.academic_humanizer import (
    SKILL_PATH,
    change_report,
    humanize_paper,
    prose_paragraphs,
    rejection_reason,
    skill_rules,
)

PAPER = """# A Title Long Enough To Be Taken For A Paragraph Of Prose

## Abstract

It is worth noting that the prediction held in 36 of 48 cases — a remarkable result for this map.

## Method

The map is area preserving for any sequence $K_n$ and the strength σ is fixed [chirikov1979universal].

$$
p = q and this line of the equation has more than eight words in it
$$

| Column one of the table | and a second column with many words in it |

**Table 1.** Median crossing times for the twelve spectra that were used in the tests.

1. We delve into the intricate response of the orbits to one single frequency.
2. We compare noise with line spectra of the same strength in two settings.

```julia
x = 1 # a code comment that is long enough to look like a sentence
```

## Results

The data suggest that slow noise may shorten the passage, which is not seen at K = 1.05.

## AI Usage Disclosure

This manuscript was drafted with the assistance of a large language model by the author.

## References

[1] Chirikov, B. V. A universal instability of many-dimensional oscillator systems, Physics Reports.
"""
CLEAN_ABSTRACT_LONG = "The prediction held in 36 of 48 cases, a strong result for this map."


def test_only_prose_can_be_edited() -> None:
    texts = [p.text for p in prose_paragraphs(PAPER)]
    assert [t.split()[0] for t in texts] == ["It", "The", "**Table", "1.", "2.", "The"]


def test_skill_is_read_without_its_frontmatter() -> None:
    rules = skill_rules()
    assert rules.startswith("# Academic Humanizer")
    assert "allowed-tools" not in rules
    assert "MIT License" in (SKILL_PATH.parent / "LICENSE").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            "Moreover, the method is robust — it loses 2 points under noise, versus 11 for the baseline.",
            "The method loses 2 points under noise, versus 11 for the baseline (Table 1).",
        ),
        (
            "We demonstrate that the rate not only grows with $K$ but also depends on the spectrum.",
            "The rate grows with $K$ and depends on the spectrum.",
        ),
        (
            "These results suggest, as in [mackay1984a; meiss2015b], that the barrier plays a crucial role.",
            "As in [mackay1984a; meiss2015b], these results suggest that the barrier matters.",
        ),
    ],
)
def test_wording_edits_are_accepted(before: str, after: str) -> None:
    assert rejection_reason(before, after, PAPER) == ""


@pytest.mark.parametrize(
    ("before", "after", "reason"),
    [
        ("It was 3.1 for A and 2.5 for B here.", "It was 2.5 for A and 3.1 for B here.", "number"),
        (
            "The time fell in most of the runs.",
            "The time fell by 12% in most of the runs.",
            "number",
        ),
        ("It held in three of the seeds.", "It held in four of the seeds.", "number in words"),
        ("Noise speeds the passage [a2000b].", "Noise speeds the passage in maps.", "citation"),
        (
            "The strength $\\sigma$ is fixed here.",
            "The strength $\\tau$ is fixed here.",
            "equation",
        ),
        ("The time at σ ≤ δ is long here.", "The time at σ < δ is long here.", "equation"),
        ("This may shorten the whole passage.", "This shortens the whole passage.", "hedge"),
        ("The data show a faster passage.", "The data prove a faster passage.", "stronger"),
        ("The effect is not seen at all sizes.", "The effect is seen at all sizes.", "negation"),
        ("See Table 1 for all of the times.", "See Table 7 for all of the times.", "reference"),
        ("The passage takes longer, and the cause is unknown to us.", "It is long.", "length"),
    ],
)
def test_edits_that_change_the_content_are_refused(before: str, after: str, reason: str) -> None:
    assert reason in rejection_reason(before, after, PAPER)


def test_edits_are_put_back_and_the_rest_is_untouched() -> None:
    seen: list[str] = []

    def ask(marked: str) -> tuple[str, bool]:
        seen.append(marked)
        return (
            f"[[P1]] {CLEAN_ABSTRACT_LONG}\n\n"
            "[[P4]] 1. We measure the response of the orbits to one single frequency.\n"
            "[[P6]] The data prove that slow noise shortens the passage, not seen at K = 1.05.\n"
            "[[P99]] Not a paragraph of this paper.\n"
            "[[REPORT]]\nRemoved one filler opener.",
            False,
        )

    result = humanize_paper(PAPER, ask)
    assert "[[P1]] It is worth noting" in seen[0]
    expected = PAPER.replace(
        "It is worth noting that the prediction held in 36 of 48 cases — a remarkable result for "
        "this map.",
        CLEAN_ABSTRACT_LONG,
    ).replace("We delve into the intricate response", "We measure the response")
    assert result.text == expected
    assert [r[2] for r in result.rejected] == ["hedge removed"]
    report = change_report(result)
    assert "6 paragraphs checked, 2 edited, 1 edits refused" in report
    assert "Removed one filler opener." in report


def test_a_cut_reply_loses_only_its_last_paragraph() -> None:
    reply = f"[[P1]] {CLEAN_ABSTRACT_LONG}\n[[P2]] The map is area preserving for any"
    result = humanize_paper(PAPER, lambda _: (reply, True))
    assert len(result.accepted) == 1 and not result.rejected
    assert "token limit" in result.problem


def test_a_useless_reply_changes_nothing() -> None:
    result = humanize_paper(PAPER, lambda _: ("Here is your paper!", False))
    assert result.text == PAPER
    assert result.problem


class _Llm:
    """Returns the paper for the formatting call, and *edit* for the skill call."""

    def __init__(self, edit: str | Exception) -> None:
        self.edit = edit
        self.skill_prompts: list[str] = []

    def chat(self, messages: list[dict[str, str]], **_: object) -> LLMResponse:
        if "# Academic Humanizer" not in messages[0]["content"]:
            return LLMResponse(content=PAPER, model="fake")
        self.skill_prompts.append(messages[-1]["content"])
        if isinstance(self.edit, Exception):
            raise self.edit
        return LLMResponse(content=self.edit, model="fake")


def _export(tmp_path: Path, llm: _Llm, humanizer: dict[str, object]) -> tuple[str, Path]:
    run_dir = tmp_path / "run"
    (run_dir / "stage-19").mkdir(parents=True)
    (run_dir / "stage-19" / "paper_revised.md").write_text(PAPER, encoding="utf-8")
    stage_dir = run_dir / "stage-22"
    stage_dir.mkdir()
    config = RCConfig.from_dict(
        {
            "project": {"name": "t"},
            "research": {"topic": "chaos in area-preserving maps"},
            "runtime": {"timezone": "UTC"},
            "notifications": {"channel": "console"},
            "knowledge_base": {"root": "kb"},
            "llm": {"base_url": "http://localhost", "api_key_env": "NONE"},
            "writing": {"humanizer": humanizer},
        },
        project_root=tmp_path,
        check_paths=False,
    )
    _execute_export_publish(stage_dir, run_dir, config, AdapterBundle(), llm=llm)  # type: ignore[arg-type]
    return (stage_dir / "paper_final.md").read_text(encoding="utf-8"), stage_dir


def test_stage_22_exports_the_edited_text(tmp_path: Path) -> None:
    sample = tmp_path / "mine.md"
    sample.write_text("Orbits leak slowly.", encoding="utf-8")
    llm = _Llm(f"[[P1]] {CLEAN_ABSTRACT_LONG}\n[[REPORT]] ok")
    final, stage_dir = _export(tmp_path, llm, {"voice_sample": str(sample)})
    assert CLEAN_ABSTRACT_LONG in final
    assert "Orbits leak slowly." in llm.skill_prompts[0]
    assert (stage_dir / "humanizer_report.md").exists()


def test_stage_22_keeps_the_paper_when_the_edit_fails(tmp_path: Path) -> None:
    final, _ = _export(tmp_path, _Llm(RuntimeError("no credit")), {})
    assert "It is worth noting" in final


def test_the_edit_can_be_turned_off(tmp_path: Path) -> None:
    llm = _Llm("")
    _export(tmp_path, llm, {"enabled": False})
    assert not llm.skill_prompts


def test_the_edit_is_on_by_default() -> None:
    assert _parse_writing_config({}).humanizer.enabled
