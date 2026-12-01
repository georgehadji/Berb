"""Targeted citation resolution (PaperOrchestra PR6).

The structured outline (``berb/writing/paper_plan.py``) names works a section
should cite: datasets, baselines, metrics. Stage 4 may never have retrieved
them. :func:`resolve_hints` asks the LLM once for each hint's canonical title,
looks each title up in the literature APIs, and keeps a hit only when its
title and year match. Every bibliographic field comes from the API record;
the LLM only supplies the query.

Pure: the LLM call and the search are injected, so this module does no I/O.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from berb.literature.models import Paper
from berb.literature.search import _normalise_title
from berb.literature.verify import title_similarity

if TYPE_CHECKING:
    from berb.writing.paper_plan import CitationHint

logger = logging.getLogger(__name__)

Outcome = Literal[
    "resolved",  # a new paper, to be added to the bibliography
    "duplicate",  # already in the bibliography; cite_key is the existing key
    "no_title",  # the LLM proposed no title
    "no_match",  # the search returned nothing
    "low_similarity",  # the best hit's title is too far from the proposed one
    "year_mismatch",  # the best hit is more than a year off the hint's year
    "key_conflict",  # a different paper already holds this cite key
    "search_error",  # the search raised
    "capped",  # beyond max_hints; not looked up
]


@dataclass(frozen=True)
class ResolvedHint:
    hint: CitationHint
    outcome: Outcome = "no_title"
    title: str | None = None  # the canonical title the LLM proposed
    paper: Paper | None = None  # the API record, for "resolved" only
    similarity: float = 0.0
    cite_key: str | None = None  # for "resolved" and "duplicate"

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.hint.kind,
            "name": self.hint.name,
            "year_hint": self.hint.year_hint,
            "proposed_title": self.title,
            "outcome": self.outcome,
            "similarity": round(self.similarity, 3),
            "cite_key": self.cite_key,
            "paper": self.paper.to_dict() if self.paper else None,
        }


def resolve_hints(
    hints: Sequence[CitationHint],
    *,
    propose_titles: Callable[[Sequence[CitationHint]], Sequence[str | None]],
    search: Callable[[str], Sequence[Paper]],
    existing: Mapping[str, str] | None = None,
    max_hints: int = 20,
    min_similarity: float = 0.80,
) -> tuple[ResolvedHint, ...]:
    """Resolve outline citation hints to papers; never raises.

    ``existing`` maps a normalised title (``search._normalise_title``) to the
    cite key the bibliography already holds for it. Hints are deduplicated by
    name and capped at ``max_hints`` before the single ``propose_titles``
    call; hints past the cap come back as ``capped``. A hit is kept only when
    its title similarity reaches ``min_similarity`` and, when both years are
    known, it is within a year of ``year_hint``.

    Known limit: similarity compares the hit with the LLM's *proposed* title,
    so it proves the paper exists, not that it is the right paper for the
    hint. A wrong but real title passes unless ``year_hint`` contradicts it.
    ``targeted_citations.json`` records the proposed title for every hint so
    an eval can audit this.
    """
    unique: list[CitationHint] = []
    seen: set[str] = set()
    for h in hints:
        name = _normalise_title(h.name)
        if name and name not in seen:
            seen.add(name)
            unique.append(h)
    capped = tuple(ResolvedHint(h, "capped") for h in unique[max_hints:])
    unique = unique[:max_hints]
    if not unique:
        return capped
    try:
        titles = list(propose_titles(unique))
        if len(titles) != len(unique):
            raise ValueError(f"{len(titles)} titles for {len(unique)} hints")
    except Exception:  # noqa: BLE001 - optional enrichment; the outline stands without it
        logger.warning("Targeted citations: title proposal failed", exc_info=True)
        return tuple(ResolvedHint(h) for h in unique) + capped

    known = dict(existing or {})
    taken = set(known.values())
    out: list[ResolvedHint] = []
    for hint, raw in zip(unique, titles, strict=True):
        title = raw.strip() if isinstance(raw, str) else ""
        if not title:
            out.append(ResolvedHint(hint))
            continue
        try:
            hits = [p for p in search(title) if p.title]
        except Exception:  # noqa: BLE001 - one failed lookup must not stop the rest
            logger.warning("Targeted citations: search failed for %r", title, exc_info=True)
            out.append(ResolvedHint(hint, "search_error", title))
            continue
        if not hits:
            out.append(ResolvedHint(hint, "no_match", title))
            continue
        sim, best = max(((title_similarity(title, p.title), p) for p in hits), key=lambda x: x[0])
        if sim < min_similarity:
            out.append(ResolvedHint(hint, "low_similarity", title, similarity=sim))
            continue
        if hint.year_hint and best.year and abs(best.year - hint.year_hint) > 1:
            out.append(ResolvedHint(hint, "year_mismatch", title, similarity=sim))
            continue
        norm = _normalise_title(best.title)
        if norm in known:
            out.append(ResolvedHint(hint, "duplicate", title, similarity=sim, cite_key=known[norm]))
            continue
        key = best.cite_key
        if key in taken:
            out.append(ResolvedHint(hint, "key_conflict", title, similarity=sim))
            continue
        known[norm] = key
        taken.add(key)
        out.append(ResolvedHint(hint, "resolved", title, best, sim, key))
    return tuple(out) + capped


def merge_candidates(existing_jsonl: str, papers: Sequence[Paper]) -> str:
    """``existing_jsonl`` with one ``source="targeted"`` row per paper appended.

    Returns the input unchanged when there is nothing to add.
    """
    if not papers:
        return existing_jsonl
    rows = "\n".join(
        json.dumps({**p.to_dict(), "source": "targeted"}, ensure_ascii=False) for p in papers
    )
    base = existing_jsonl.rstrip("\n")
    return f"{base}\n{rows}\n" if base else f"{rows}\n"


def merge_bibtex(existing_bib: str, papers: Sequence[Paper]) -> str:
    """``existing_bib`` with each paper's BibTeX entry appended.

    Returns the input unchanged when there is nothing to add.
    """
    if not papers:
        return existing_bib
    entries = "\n\n".join(p.to_bibtex() for p in papers)
    base = existing_bib.rstrip()
    return f"{base}\n\n{entries}\n" if base else f"{entries}\n"
