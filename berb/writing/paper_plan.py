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
# Plausible range for a section with no canonical target; validate_plan allows
# half the low end to double the high end, i.e. 50-3000 words.
_ANY_SECTION_WORDS: Final = (100, 1500)

# Stage 17's three drafting calls, by canonical heading.
CALL_SECTIONS: Final[tuple[tuple[str, ...], ...]] = (
    ("title", "abstract", "introduction", "related work"),
    ("method", "experiments"),
    ("results", "discussion", "limitations", "conclusion"),
)
# The same groups for matching a plan, which may also hold a broader-impact part.
CALL_GROUPS: Final[tuple[frozenset[str], ...]] = (
    *(frozenset(names) for names in CALL_SECTIONS[:-1]),
    frozenset({*CALL_SECTIONS[-1], "broader impact"}),
)


class CitationHint(BaseModel):
    model_config = _FROZEN
    kind: Literal["dataset", "baseline", "metric", "method", "background"]
    name: str
    description: str = ""
    year_hint: int | None = None
    cite_key: str | None = None  # set by stage 16 when the hint resolves (PR6)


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
    if figures is None:
        if s.figure_ids:
            lines.append("Figures: " + ", ".join(s.figure_ids))
    else:
        # Ids missing from the current inventory (stage 14 re-ran) are skipped.
        refs = [figures[f] for f in s.figure_ids if f in figures]
        if refs:
            lines.append("Embed these figures in this section and discuss each one:")
            lines += [f"  {_embed(r)}" for r in refs]
    if s.table_ids:
        lines.append("Tables: " + ", ".join(s.table_ids))
    for h in s.citation_hints:
        # Never an unconditional order to cite: an unresolved hint has no key,
        # and stage 17's pre-verify may still drop a resolved one. Either way
        # the writer would invent a key for a work outside the bibliography.
        year = f" ({h.year_hint})" if h.year_hint else ""
        desc = f" — {h.description}" if h.description else ""
        cite = f"Cite [{h.cite_key}] if it is" if h.cite_key else "Cite if"
        lines.append(
            f"{cite} listed in AVAILABLE REFERENCES ({h.kind}): {h.name}{desc}{year}; "
            "otherwise mention it without a citation"
        )
    if s.target_words:
        lines.append(f"Target length: ~{s.target_words} words")
    return "\n".join(lines)


def _embed(ref: FigureRef) -> str:
    return f"![{ref.caption or ref.title or ref.figure_id}](charts/{ref.file})"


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
    dropped. Title candidates and Related Work clusters go to call 1. Figures
    the plan does not assign are still offered to call 3 (Results onward).
    """
    buckets: list[list[str]] = [[_render_titles(plan.title_candidates)], [], []]
    group = 0
    for s in plan.sections:
        canon = canonical_heading(s.heading)
        group = next((i for i, g in enumerate(CALL_GROUPS) if canon in g), group)
        buckets[group].append(_render_section(s, figures))
    buckets[0].append(_render_clusters(plan.related_work))
    assigned = {f for s in plan.sections for f in s.figure_ids}
    unassigned = [r for fid, r in figures.items() if fid not in assigned]
    # With no assignments stage 17 keeps its own figure list; don't repeat it.
    if assigned and unassigned:
        buckets[2].append(
            "## Other Available Figures\nEmbed any of these where they support a claim:\n"
            + "\n".join(f"  {_embed(r)}" for r in unassigned)
        )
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

    Drops figure ids stage 14 did not produce and repeats of an id already
    placed in an earlier section (a figure is embedded once). Clears any
    ``cite_key`` the LLM put on a citation hint. Resets a
    ``target_words`` outside half-to-double the canonical range, or outside
    :data:`_ANY_SECTION_WORDS` for a section with no canonical range. Flags a
    lone Related Work cluster (one subsection is not a structure).
    """
    findings: list[Finding] = []
    sections: list[SectionPlan] = []
    placed: set[str] = set()
    for s in plan.sections:
        keep: list[str] = []
        for f in s.figure_ids:
            if f in figure_ids and f not in placed:
                keep.append(f)
                placed.add(f)
        unknown = [f for f in s.figure_ids if f not in figure_ids]
        repeated = [f for f in s.figure_ids if f in figure_ids and f not in keep]
        if unknown:
            findings.append(
                _finding(
                    f"Outline assigned figure(s) stage 14 did not produce to '{s.heading}'",
                    s.heading,
                    unknown,
                )
            )
        if repeated:
            findings.append(
                _finding(
                    f"Figure(s) already placed earlier dropped from '{s.heading}'",
                    s.heading,
                    repeated,
                )
            )
        words = s.target_words
        lo, hi = section_targets.get(canonical_heading(s.heading), _ANY_SECTION_WORDS)
        if words is not None and not lo // 2 <= words <= hi * 2:
            findings.append(
                _finding(f"Ignored implausible target of {words} words", s.heading, [str(words)])
            )
            words = None
        # cite_key is stage 16's to fill from a real lookup, never the LLM's.
        hints = [h.model_copy(update={"cite_key": None}) for h in s.citation_hints]
        sections.append(
            s.model_copy(
                update={"figure_ids": keep, "target_words": words, "citation_hints": hints}
            )
        )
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
