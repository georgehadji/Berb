"""Paper-vs-paper evaluation: citation precision/recall and a debiased pairwise judge.

PaperOrchestra PR3. Everything here is pure or takes an injected ``judge``
callable, so CI runs it without an LLM. ``berb eval`` (``cli.cmd_eval``) is the
only entry point. Kept apart from ``evaluation_framework.py``, which scores
code and maths benchmarks.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from berb.literature.verify import parse_bibtex_entries, title_similarity
from berb.utils.json_parse import parse_llm_json

TITLE_MATCH_THRESHOLD: Final = 0.80

# New-style arXiv ids only (shortcut: old-style ids like hep-th/9901001 are not read).
# Each pattern below supplies its own left anchor (^, "abs/", "arxiv.").
_ARXIV_ID: Final = r"(\d{4}\.\d{4,5})(?:v\d+)?(?![\d.])"
_RE_ARXIV_BARE: Final = re.compile(rf"^(?:arxiv:)?{_ARXIV_ID}$", re.IGNORECASE)
_RE_ARXIV_URL: Final = re.compile(rf"arxiv\.org/(?:abs|pdf)/{_ARXIV_ID}", re.IGNORECASE)
_RE_ARXIV_DOI: Final = re.compile(rf"^10\.48550/arxiv\.{_ARXIV_ID}$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Citation metrics
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Ref:
    """A bibliography entry reduced to the identifiers used for matching."""

    key: str
    title: str
    doi: str = ""
    arxiv: str = ""


@dataclass(frozen=True)
class CitationScore:
    precision: float
    recall: float
    f1: float
    p0_recall: float | None  # None when the reference has no P0 entries
    p1_recall: float | None
    n_generated: int
    n_reference: int

    def to_dict(self) -> dict[str, float | int | None]:
        return {
            "precision": self.precision,
            "recall": self.recall,
            "f1": self.f1,
            "p0_recall": self.p0_recall,
            "p1_recall": self.p1_recall,
            "n_generated": self.n_generated,
            "n_reference": self.n_reference,
        }


def _norm_doi(doi: str) -> str:
    d = doi.strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        d = d.removeprefix(prefix)
    return d


def _arxiv_id(entry: dict[str, str]) -> str:
    """arXiv id from fields that really name one; ``""`` otherwise."""
    sources = (
        (_RE_ARXIV_BARE, entry.get("eprint", "").strip()),
        (_RE_ARXIV_BARE, entry.get("arxiv", "").strip()),
        (_RE_ARXIV_URL, entry.get("url", "")),
        (_RE_ARXIV_DOI, _norm_doi(entry.get("doi", ""))),
    )
    for pattern, value in sources:
        m = pattern.search(value)
        if m:
            return m.group(1)
    return ""


def refs_from_bibtex(bib_text: str) -> tuple[Ref, ...]:
    """Parse BibTeX text into :class:`Ref` records (entries without a title keep ``""``)."""
    return tuple(
        Ref(
            key=e["key"],
            title=e.get("title", ""),
            doi=_norm_doi(e.get("doi", "")),
            arxiv=_arxiv_id(e),
        )
        for e in parse_bibtex_entries(bib_text)
    )


def same_paper(a: Ref, b: Ref) -> bool:
    """Equal DOI or arXiv id, else title similarity >= :data:`TITLE_MATCH_THRESHOLD`.

    Identifiers confirm a match but never veto one: a preprint and its venue
    version carry different DOIs yet are the same paper. The cost is that a
    wrong DOI on a near-identical title still counts as a hit; P/R measures
    which papers are cited, and bibliography validity is ``literature.verify``'s job.
    """
    if a.doi and a.doi == b.doi:
        return True
    if a.arxiv and a.arxiv == b.arxiv:
        return True
    return bool(a.title and b.title) and title_similarity(a.title, b.title) >= TITLE_MATCH_THRESHOLD


def citation_prf(
    generated: Sequence[Ref],
    reference: Sequence[Ref],
    p0: Collection[str] = frozenset(),
) -> CitationScore:
    """Precision / recall / F1 of *generated* against *reference*.

    *p0* holds the reference cite keys that must be cited (core papers);
    every other reference entry is P1. Recall is over reference entries that
    any generated entry matches.
    """
    gen_hit = sum(any(same_paper(g, r) for r in reference) for g in generated)
    ref_hit = [any(same_paper(g, r) for g in generated) for r in reference]
    precision = gen_hit / len(generated) if generated else 0.0
    recall = sum(ref_hit) / len(reference) if reference else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0

    def _recall(wanted: bool) -> float | None:
        flags = [hit for r, hit in zip(reference, ref_hit, strict=True) if (r.key in p0) is wanted]
        return sum(flags) / len(flags) if flags else None

    return CitationScore(
        precision, recall, f1, _recall(True), _recall(False), len(generated), len(reference)
    )


# ---------------------------------------------------------------------------
# Pairwise judge
# ---------------------------------------------------------------------------


class Winner(StrEnum):
    A = "a"
    B = "b"
    TIE = "tie"


@dataclass(frozen=True)
class SxSResult:
    winner: Winner  # in the caller's A/B labelling
    order_ab: Winner  # verdict with A shown first, mapped back to A/B labels
    order_ba: Winner  # verdict with B shown first, mapped back to A/B labels
    position_flip: bool  # the two orders disagreed

    def to_dict(self) -> dict[str, str | bool]:
        return {
            "winner": self.winner.value,
            "order_ab": self.order_ab.value,
            "order_ba": self.order_ba.value,
            "position_flip": self.position_flip,
        }


# judge(first_text, second_text) -> "first" | "second" | "tie"
Judge = Callable[[str, str], str]

DEFAULT_CRITERIA: Final = (
    "scientific depth, strength of evidence, clarity of argument, and how well "
    "claims are tied to cited work"
)

_JUDGE_PROMPT: Final = (
    "Two papers are shown in arbitrary order. Decide which is better on: {criteria}.\n"
    "Do not reward length. Do not assume the first paper is better.\n"
    'Reply with JSON only: {{"winner": "first" | "second" | "tie"}}.\n\n'
    "=== FIRST ===\n{first}\n\n=== SECOND ===\n{second}\n"
)


def llm_judge(llm: Any, *, criteria: str = DEFAULT_CRITERIA, model: str | None = None) -> Judge:
    """Adapt an ``LLMClient`` to the :data:`Judge` callable."""

    def judge(first: str, second: str) -> str:
        prompt = _JUDGE_PROMPT.format(criteria=criteria, first=first, second=second)
        kwargs: dict[str, Any] = {"temperature": 0.0}
        if model:
            kwargs["model"] = model
        resp = llm.chat([{"role": "user", "content": prompt}], **kwargs)
        data = parse_llm_json(resp.content, {})
        verdict = str(data.get("winner", "tie")).strip().lower() if isinstance(data, dict) else ""
        return verdict if verdict in ("first", "second") else "tie"

    return judge


def sxs(a_md: str, b_md: str, *, judge: Judge) -> SxSResult:
    """Judge *a_md* against *b_md* in both orders.

    A side wins only when both orders agree; any disagreement is a tie and is
    recorded as a position flip (a bias statistic, not an error).
    """
    ab = {"first": Winner.A, "second": Winner.B}.get(judge(a_md, b_md), Winner.TIE)
    ba = {"first": Winner.B, "second": Winner.A}.get(judge(b_md, a_md), Winner.TIE)
    return SxSResult(ab if ab == ba else Winner.TIE, ab, ba, ab != ba)


def wilson_interval(wins: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for a proportion; ``(0, 1)`` when ``n == 0``."""
    if n == 0:
        return 0.0, 1.0
    p = wins / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


@dataclass(frozen=True)
class SxSSummary:
    a_wins: int
    b_wins: int
    ties: int
    flip_rate: float
    a_win_rate: float  # A wins / decisive (non-tie) pairs
    a_win_ci: tuple[float, float]

    def to_dict(self) -> dict[str, object]:
        return {
            "a_wins": self.a_wins,
            "b_wins": self.b_wins,
            "ties": self.ties,
            "flip_rate": self.flip_rate,
            "a_win_rate": self.a_win_rate,
            "a_win_ci": list(self.a_win_ci),
        }


def summarize(results: Sequence[SxSResult]) -> SxSSummary:
    a = sum(r.winner is Winner.A for r in results)
    b = sum(r.winner is Winner.B for r in results)
    decisive = a + b
    return SxSSummary(
        a_wins=a,
        b_wins=b,
        ties=len(results) - decisive,
        flip_rate=sum(r.position_flip for r in results) / len(results) if results else 0.0,
        a_win_rate=a / decisive if decisive else 0.0,
        a_win_ci=wilson_interval(a, decisive),
    )
