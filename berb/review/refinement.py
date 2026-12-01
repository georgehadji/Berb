"""Score-gated revision loop: keep the best draft, never the last one.

PaperOrchestra's refinement accepts a revision only if the re-review score
does not fall. This module is that rule with a noise band (LLM review scores
jitter) plus Berb's integrity vetoes as accept conditions. Everything here is
pure: the stage injects the revise / review / guard callables, so the loop is
testable with lambdas and no LLM.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from berb.integrity.findings import Finding, Severity
from berb.review.ensemble import MetaReview, Review, ReviewDimension

logger = logging.getLogger(__name__)


class RevisionOutcome(StrEnum):
    ACCEPTED_IMPROVED = "accepted_improved"
    ACCEPTED_NEUTRAL = "accepted_neutral"
    REJECTED_WORSE = "rejected_worse"  # stop
    REJECTED_DEGRADED = "rejected_degraded"  # equal overall, sub-axes net loss; stop
    REJECTED_INTEGRITY = "rejected_integrity"  # guard veto; continue
    REJECTED_LENGTH = "rejected_length"  # length guard; continue
    SKIPPED_ERROR = "skipped_error"  # LLM/review failure; continue


_ACCEPTED = frozenset({RevisionOutcome.ACCEPTED_IMPROVED, RevisionOutcome.ACCEPTED_NEUTRAL})
_STOPPING = frozenset({RevisionOutcome.REJECTED_WORSE, RevisionOutcome.REJECTED_DEGRADED})


class RevisionRejectedError(Exception):
    """Raised by a ``revise`` callable that produced an unusable candidate."""

    def __init__(self, outcome: RevisionOutcome = RevisionOutcome.REJECTED_LENGTH) -> None:
        super().__init__(outcome.value)
        self.outcome = outcome


@dataclass(frozen=True)
class ScoreCard:
    overall: float
    dimensions: Mapping[ReviewDimension, float]
    n_real: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall": self.overall,
            "dimensions": {d.value: v for d, v in self.dimensions.items()},
            "n_real": self.n_real,
        }


def scorecard(reviews: Sequence[Review], meta: MetaReview) -> ScoreCard:
    """Condense an ensemble result. Unavailable placeholder reviews are ignored."""
    real = [r for r in reviews if r.available]
    dims: dict[ReviewDimension, float] = {}
    for dim in ReviewDimension:
        vals = [r.scores[dim] for r in real if dim in r.scores]
        if vals:
            dims[dim] = sum(vals) / len(vals)
    return ScoreCard(overall=float(meta.average_score), dimensions=dims, n_real=len(real))


def decide(
    before: ScoreCard,
    after: ScoreCard,
    *,
    epsilon: float,
    vetoes: Sequence[Finding] = (),
) -> RevisionOutcome:
    """PaperOrchestra's accept/revert rule with an ``epsilon`` noise band."""
    if any(v.severity is Severity.BLOCK for v in vetoes):
        return RevisionOutcome.REJECTED_INTEGRITY
    if after.n_real == 0:
        return RevisionOutcome.SKIPPED_ERROR
    delta = after.overall - before.overall
    if delta >= epsilon:
        return RevisionOutcome.ACCEPTED_IMPROVED
    if delta <= -epsilon:
        return RevisionOutcome.REJECTED_WORSE
    diffs = [
        after.dimensions[d] - before.dimensions[d]
        for d in before.dimensions
        if d in after.dimensions
    ]
    gains = sum(x for x in diffs if x > 0)
    losses = -sum(x for x in diffs if x < 0)
    if losses > gains:
        return RevisionOutcome.REJECTED_DEGRADED
    return RevisionOutcome.ACCEPTED_NEUTRAL


@dataclass(frozen=True)
class RefinementRound:
    index: int
    outcome: RevisionOutcome
    before: ScoreCard
    after: ScoreCard | None
    findings: tuple[Finding, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "outcome": self.outcome.value,
            "before": self.before.to_dict(),
            "after": self.after.to_dict() if self.after else None,
            "findings": [f.message for f in self.findings],
        }


@dataclass(frozen=True)
class RefinementResult:
    best_text: str
    best_score: ScoreCard
    best_reviews: tuple[Review, ...]
    rounds: tuple[RefinementRound, ...]


def refine(
    draft: str,
    baseline: tuple[ScoreCard, Sequence[Review]],
    *,
    revise: Callable[[str, Sequence[Review]], str],
    review: Callable[[str], tuple[ScoreCard, Sequence[Review]]],
    guard: Callable[[str, str], Sequence[Finding]],
    max_rounds: int,
    epsilon: float,
) -> RefinementResult:
    """Revise up to ``max_rounds`` times and return the best text seen.

    The caller must pass a usable baseline (``n_real > 0``). Stops on
    ``REJECTED_WORSE`` / ``REJECTED_DEGRADED``; integrity, length and error
    outcomes consume a round but do not stop the loop. A rejected candidate
    is never returned.
    """
    best_text = draft
    best_card, best_reviews = baseline[0], tuple(baseline[1])
    rounds: list[RefinementRound] = []
    for index in range(1, max_rounds + 1):
        try:
            candidate = revise(best_text, best_reviews)
        except RevisionRejectedError as exc:
            rounds.append(RefinementRound(index, exc.outcome, best_card, None, ()))
            continue
        except Exception:  # noqa: BLE001 — a failed revision must not abort the stage
            logger.warning("Refinement round %d: revise failed", index, exc_info=True)
            rounds.append(
                RefinementRound(index, RevisionOutcome.SKIPPED_ERROR, best_card, None, ())
            )
            continue

        vetoes = tuple(guard(best_text, candidate))
        if any(v.severity is Severity.BLOCK for v in vetoes):
            # A vetoed candidate is rejected whatever it scores: skip the review call.
            rounds.append(
                RefinementRound(index, RevisionOutcome.REJECTED_INTEGRITY, best_card, None, vetoes)
            )
            continue

        try:
            card, new_reviews = review(candidate)
        except Exception:  # noqa: BLE001
            logger.warning("Refinement round %d: review failed", index, exc_info=True)
            rounds.append(
                RefinementRound(index, RevisionOutcome.SKIPPED_ERROR, best_card, None, vetoes)
            )
            continue

        outcome = decide(best_card, card, epsilon=epsilon, vetoes=vetoes)
        rounds.append(RefinementRound(index, outcome, best_card, card, vetoes))
        if outcome in _ACCEPTED:
            best_text, best_card, best_reviews = candidate, card, tuple(new_reviews)
        if outcome in _STOPPING:
            break
    return RefinementResult(best_text, best_card, best_reviews, tuple(rounds))
