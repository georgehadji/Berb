"""Invented abstracts from a base model, as raw ideas for research topics.

The model is shown real abstracts and writes the next one. Nothing in a draft was ever
computed, so it is an idea and never a source. In the blind rating of 2027-01-02 a
researcher gave the topics built on drafts 9.2 of 10 (5 topics) and the reasoning model's
own 8.2 (6 topics); chance alone gives such a lead about 1 time in 5.
"""

from __future__ import annotations

import logging
import random
import re
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import TYPE_CHECKING

from berb.literature.models import Paper

if TYPE_CHECKING:
    from berb.llm.client import LLMConfig

logger = logging.getLogger(__name__)

_MAX_TOKENS = 600
_SHOWN = 6
"""Real abstracts in front of each draft."""
_ABSTRACT_CHARS = 2000
_MIN_ABSTRACT_CHARS = 300
_BATCH = 8
_END = "###"


@dataclass(frozen=True)
class Draft:
    """An abstract that a model invented."""

    title: str
    abstract: str


def _prompt(papers: Sequence[Paper], year: int) -> str:
    """Real papers as a list of records that ends where the next one begins."""
    records = [
        f"Title: {p.title}\nYear: {year}\n"
        f"Abstract: {' '.join(p.abstract.split())[:_ABSTRACT_CHARS]}"
        for p in papers
    ]
    return f"\n\n{_END}\n\n".join([*records, "Title:"])


def _read(text: str, known: Sequence[str]) -> Draft | None:
    """The draft, or None if it is incomplete or repeats a title in *known*."""
    match = re.match(r"\s*(.+?)\s*\n(?:Year:[^\n]*\n)?\s*Abstract:\s*(.+)", text, re.S)
    if not match:
        return None
    title, abstract = match[1], " ".join(match[2].split())
    if "\n" in title or len(abstract) < _MIN_ABSTRACT_CHARS:
        return None
    if any(SequenceMatcher(None, title.lower(), k.lower()).ratio() > 0.8 for k in known):
        return None
    return Draft(title, abstract)


def write_drafts(
    config: LLMConfig | None, papers: Sequence[Paper], count: int, *, year: int
) -> list[Draft]:
    """Ask for *count* drafts in the style of *papers* and keep the complete, new ones.

    Returns what it has when the calls fail or the money runs low: drafts are an extra
    source of topics, and the others must still work.
    """
    from berb.llm.completions import complete
    from berb.llm.cost_tracker import SpendingLimitReachedError, get_cost_tracker
    from berb.llm.registry import DRAFT_MODEL
    from berb.llm.rerank import on_openrouter

    shown = [p for p in papers if p.abstract]
    if count < 1 or not shown:
        return []
    if config is None or not on_openrouter(config):
        logger.warning("No drafts: %s is only on OpenRouter", DRAFT_MODEL)
        return []
    llm = config
    known = [p.title for p in shown]
    prompts = [
        _prompt(random.Random(n).sample(shown, min(_SHOWN, len(shown))), year) for n in range(count)
    ]

    def one(number: int) -> str | None:
        return complete(
            llm, DRAFT_MODEL, prompts[number], max_tokens=_MAX_TOKENS, stop=[_END], seed=number
        )

    drafts: dict[str, Draft] = {}
    with ThreadPoolExecutor(_BATCH) as pool:
        for start in range(0, count, _BATCH):
            numbers = range(start, min(start + _BATCH, count))
            tracker = get_cost_tracker()
            most = sum(tracker.most_usd(DRAFT_MODEL, len(prompts[n]), _MAX_TOKENS) for n in numbers)
            if not tracker.can_afford(most):
                logger.warning("Too little money left for more drafts: %d of %d", start, count)
                break
            failures = 0
            for job in [pool.submit(one, n) for n in numbers]:
                try:
                    draft = _read(job.result() or "", known)
                except SpendingLimitReachedError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.warning("A draft failed: %s", exc)
                    failures += 1
                    continue
                if draft:  # two drafts of one title are one idea
                    drafts.setdefault(draft.title.lower(), draft)
            if failures == len(numbers):
                logger.warning("No more drafts: every request of a batch failed")
                break
    logger.info("Topic search: %d usable drafts of %d asked for", len(drafts), count)
    return list(drafts.values())
