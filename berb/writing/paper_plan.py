"""Structured paper outline (PaperOrchestra PR5).

Stage 16 asks the LLM for a JSON outline, validates it into :class:`PaperPlan`
and renders it back to ``outline.md`` for every existing reader. Stage 17 then
hands each of its three drafting calls only the slice of the plan it writes,
with the figures the plan assigns to each section.

Pure: no LLM, no files. The models sit at the LLM boundary (``extra="ignore"``)
and are also the domain type.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from berb.integrity.findings import CheckId, Finding, Severity
from berb.prompts import _SECTION_TARGET_ALIASES, SECTION_WORD_TARGETS

_FROZEN: Final = ConfigDict(frozen=True, extra="ignore")
_RE_NUMBERING: Final = re.compile(r"^\d+(\.\d+)*\.?\s+")

# Stage 17's three drafting calls, by canonical heading.
CALL_GROUPS: Final[tuple[frozenset[str], ...]] = (
    frozenset({"title", "abstract", "introduction", "related work"}),
    frozenset({"method", "experiments"}),
    frozenset({"results", "discussion", "limitations", "broader impact", "conclusion"}),
)


class CitationHint(BaseModel):
    model_config = _FROZEN
    kind: Literal["dataset", "baseline", "metric", "method", "background"]
    name: str
    description: str = ""
    year_hint: int | None = None


class SectionPlan(BaseModel):
    model_config = _FROZEN
    heading: str
    goal: str = ""
    bullets: list[str] = []
    figure_ids: list[str] = []
    table_ids: list[str] = []
    citation_hints: list[CitationHint] = []
    target_words: int | None = None


class RelatedWorkCluster(BaseModel):
    model_config = _FROZEN
    name: str
    limitation_hypothesis: str = ""
    bridge_to_ours: str = ""
    queries: list[str] = []


class PaperPlan(BaseModel):
    model_config = _FROZEN
    title_candidates: list[str] = []
    sections: list[SectionPlan] = Field(min_length=1)
    related_work: list[RelatedWorkCluster] = []

    def render_markdown(self) -> str:
        """The whole plan as the markdown ``outline.md`` readers expect."""
        parts = (
            [_render_titles(self.title_candidates)]
            + [_render_section(s, None) for s in self.sections]
            + [_render_clusters(self.related_work)]
        )
        return "\n\n".join(p for p in parts if p)


@dataclass(frozen=True)
class FigureRef:
    """A stage-14 figure the outline may assign to a section."""

    figure_id: str
    file: str = ""  # chart filename under charts/; "" when stage 14 did not record one
    title: str = ""
    caption: str = ""
    section: str = ""


def canonical_heading(heading: str) -> str:
    """Lower-cased heading without numbering, mapped through the word-target aliases."""
    h = _RE_NUMBERING.sub("", " ".join(heading.split()).lower()).rstrip(":")
    return h if h in SECTION_WORD_TARGETS else _SECTION_TARGET_ALIASES.get(h, h)


def _render_titles(titles: Sequence[str]) -> str:
    if not titles:
        return ""
    return "## Title Candidates\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(titles, 1))


def _render_section(s: SectionPlan, figures: Mapping[str, FigureRef] | None) -> str:
    lines = [f"## {s.heading}"]
    if s.goal:
        lines.append(f"Goal: {s.goal}")
    lines += [f"- {b}" for b in s.bullets]
    if s.figure_ids:
        if figures is None:
            lines.append("Figures: " + ", ".join(s.figure_ids))
        else:
            lines.append("Embed these figures in this section and discuss each one:")
            for fid in s.figure_ids:
                ref = figures.get(fid, FigureRef(fid))
                label = ref.caption or ref.title or fid
                lines.append(
                    f"  ![{label}](charts/{ref.file})" if ref.file else f"  Figure {fid}: {label}"
                )
    if s.table_ids:
        lines.append("Tables: " + ", ".join(s.table_ids))
    for h in s.citation_hints:
        year = f" ({h.year_hint})" if h.year_hint else ""
        desc = f" — {h.description}" if h.description else ""
        lines.append(f"Cite [{h.kind}] {h.name}{desc}{year}")
    if s.target_words:
        lines.append(f"Target length: ~{s.target_words} words")
    return "\n".join(lines)


def _render_clusters(clusters: Sequence[RelatedWorkCluster]) -> str:
    if not clusters:
        return ""
    parts = ["## Related Work Clusters"]
    for c in clusters:
        block = [f"### {c.name}"]
        if c.limitation_hypothesis:
            block.append(f"Limitation: {c.limitation_hypothesis}")
        if c.bridge_to_ours:
            block.append(f"Bridge to our work: {c.bridge_to_ours}")
        parts.append("\n".join(block))
    return "\n\n".join(parts)


def call_slices(plan: PaperPlan, figures: Mapping[str, FigureRef]) -> tuple[str, str, str]:
    """The plan split across stage 17's three calls (see :data:`CALL_GROUPS`).

    A section matching no group goes with the section before it, so nothing is
    dropped. Title candidates and Related Work clusters go to call 1.
    """
    buckets: list[list[str]] = [[_render_titles(plan.title_candidates)], [], []]
    group = 0
    for s in plan.sections:
        canon = canonical_heading(s.heading)
        group = next((i for i, g in enumerate(CALL_GROUPS) if canon in g), group)
        buckets[group].append(_render_section(s, figures))
    buckets[0].append(_render_clusters(plan.related_work))
    first, second, third = ("\n\n".join(p for p in b if p) for b in buckets)
    return first, second, third


def _finding(message: str, locator: str, evidence: Sequence[str] = ()) -> Finding:
    return Finding(
        check=CheckId.OUTLINE_PLAN,
        severity=Severity.ADVISORY,
        message=message,
        locator=locator,
        evidence=tuple(evidence),
    )


def validate_plan(
    plan: PaperPlan,
    figure_ids: Collection[str],
    section_targets: Mapping[str, tuple[int, int]],
) -> tuple[PaperPlan, tuple[Finding, ...]]:
    """Clean an LLM plan against the run; never raises.

    Drops figure ids stage 14 did not produce, resets a ``target_words``
    outside half-to-double the canonical range, and flags a lone Related Work
    cluster (one subsection is not a structure).
    """
    findings: list[Finding] = []
    sections: list[SectionPlan] = []
    for s in plan.sections:
        keep = [f for f in s.figure_ids if f in figure_ids]
        dropped = [f for f in s.figure_ids if f not in figure_ids]
        if dropped:
            findings.append(
                _finding(
                    f"Outline assigned figure(s) stage 14 did not produce to '{s.heading}'",
                    s.heading,
                    dropped,
                )
            )
        words = s.target_words
        bounds = section_targets.get(canonical_heading(s.heading))
        if words is not None and (
            words <= 0 or (bounds is not None and not bounds[0] // 2 <= words <= bounds[1] * 2)
        ):
            findings.append(
                _finding(f"Ignored implausible target of {words} words", s.heading, [str(words)])
            )
            words = None
        sections.append(s.model_copy(update={"figure_ids": keep, "target_words": words}))
    if len(plan.related_work) == 1:
        findings.append(
            _finding(
                "Related Work has a single cluster; use two or more, or none",
                "related_work",
                [plan.related_work[0].name],
            )
        )
    return plan.model_copy(update={"sections": sections}), tuple(findings)


def word_targets(plan: PaperPlan) -> dict[str, tuple[int, int]]:
    """±20% ranges around each section's ``target_words``, by canonical heading."""
    return {
        canonical_heading(s.heading): (round(s.target_words * 0.8), round(s.target_words * 1.2))
        for s in plan.sections
        if s.target_words
    }
