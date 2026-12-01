"""Score-gated refinement loop (PaperOrchestra PR2): pure rule + loop."""

from __future__ import annotations

import pytest

from berb.integrity.findings import CheckId, Finding, Severity
from berb.review.ensemble import Decision, MetaReview, Review, ReviewDimension
from berb.review.refinement import (
    RevisionOutcome,
    RevisionRejectedError,
    ScoreCard,
    decide,
    refine,
    scorecard,
)

N, C = ReviewDimension.NOVELTY, ReviewDimension.CLARITY


def card(overall: float, n: float = 5.0, c: float = 5.0, n_real: int = 3) -> ScoreCard:
    return ScoreCard(overall=overall, dimensions={N: n, C: c}, n_real=n_real)


def finding(severity: Severity) -> Finding:
    return Finding(check=CheckId.TOKEN_CONSERVATION, severity=severity, message="m", locator="k")


EPS = 0.25


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        (card(5.25), RevisionOutcome.ACCEPTED_IMPROVED),  # == +epsilon
        (card(6.0), RevisionOutcome.ACCEPTED_IMPROVED),
        (card(4.75), RevisionOutcome.REJECTED_WORSE),  # == -epsilon
        (card(3.0), RevisionOutcome.REJECTED_WORSE),
        (card(5.1, n=6.0, c=5.0), RevisionOutcome.ACCEPTED_NEUTRAL),  # gains > losses
        (card(5.0), RevisionOutcome.ACCEPTED_NEUTRAL),  # exact tie
        (card(5.1, n=6.0, c=3.0), RevisionOutcome.REJECTED_DEGRADED),  # losses > gains
        (card(9.0, n_real=0), RevisionOutcome.SKIPPED_ERROR),
    ],
)
def test_decide_truth_table(after: ScoreCard, expected: RevisionOutcome) -> None:
    assert decide(card(5.0), after, epsilon=EPS) is expected


def test_block_veto_wins_over_improvement() -> None:
    out = decide(card(5.0), card(9.0), epsilon=EPS, vetoes=[finding(Severity.BLOCK)])
    assert out is RevisionOutcome.REJECTED_INTEGRITY


def test_warn_veto_does_not_reject() -> None:
    out = decide(card(5.0), card(9.0), epsilon=EPS, vetoes=[finding(Severity.WARN)])
    assert out is RevisionOutcome.ACCEPTED_IMPROVED


def _run(scores: list[ScoreCard], *, guard=lambda a, b: (), max_rounds: int = 3, revise=None):
    """Drive refine() with canned post-revision scorecards, one per review call."""
    it = iter(scores)
    n = {"rev": 0}

    def default_revise(text, reviews):
        n["rev"] += 1
        return f"{text}+{n['rev']}"

    return refine(
        "d0",
        (card(5.0), ()),
        revise=revise or default_revise,
        review=lambda text: (next(it), ()),
        guard=guard,
        max_rounds=max_rounds,
        epsilon=EPS,
    )


def test_keeps_best_across_improve_then_worse() -> None:
    res = _run([card(6.0), card(4.0)])
    assert res.best_text == "d0+1"  # the worse round-2 text is not returned
    assert res.best_score.overall == 6.0
    assert [r.outcome for r in res.rounds] == [
        RevisionOutcome.ACCEPTED_IMPROVED,
        RevisionOutcome.REJECTED_WORSE,
    ]


def test_stops_on_worse() -> None:
    res = _run([card(3.0), card(9.0)])
    assert res.best_text == "d0"
    assert len(res.rounds) == 1


def test_veto_does_not_stop_loop_and_skips_review() -> None:
    calls = {"g": 0}

    def guard(before, after):
        calls["g"] += 1
        return [finding(Severity.BLOCK)] if calls["g"] == 1 else []

    # Only one canned score: round 1 is vetoed before review is called.
    res = _run([card(6.0)], guard=guard, max_rounds=2)
    assert [r.outcome for r in res.rounds] == [
        RevisionOutcome.REJECTED_INTEGRITY,
        RevisionOutcome.ACCEPTED_IMPROVED,
    ]
    assert res.best_text == "d0+2"


def test_revision_rejected_and_errors_continue() -> None:
    state = {"i": 0}

    def revise(text, reviews):
        state["i"] += 1
        if state["i"] == 1:
            raise RevisionRejectedError()
        if state["i"] == 2:
            raise RuntimeError("llm down")
        return "good"

    res = _run([card(6.0)], revise=revise, max_rounds=3)
    assert [r.outcome for r in res.rounds] == [
        RevisionOutcome.REJECTED_LENGTH,
        RevisionOutcome.SKIPPED_ERROR,
        RevisionOutcome.ACCEPTED_IMPROVED,
    ]
    assert res.best_text == "good"


def test_review_failure_is_skipped_error() -> None:
    def boom(text):
        raise RuntimeError("review down")

    res = refine(
        "d0",
        (card(5.0), ()),
        revise=lambda t, r: "x",
        review=boom,
        guard=lambda a, b: (),
        max_rounds=1,
        epsilon=EPS,
    )
    assert res.best_text == "d0"
    assert res.rounds[0].outcome is RevisionOutcome.SKIPPED_ERROR


def test_scorecard_ignores_unavailable_reviews() -> None:
    def rev(score: int, available: bool = True) -> Review:
        return Review(
            reviewer_id="r",
            reviewer_name="r",
            scores={N: score, C: score},
            overall_score=float(score),
            decision=Decision.ACCEPT,
            strengths=[],
            weaknesses=[],
            questions_for_authors=[],
            confidence=3,
            detailed_feedback="",
            available=available,
        )

    meta = MetaReview(
        reviews=[],
        average_score=7.0,
        score_std=0.0,
        max_score=8.0,
        min_score=6.0,
        score_distribution={},
        consensus_decision=Decision.ACCEPT,
        confidence=1.0,
        meta_review_text="",
        acceptance_recommendation="",
        reviewer_conflicts=[],
    )
    sc = scorecard([rev(6), rev(8), rev(1, available=False)], meta)
    assert sc.n_real == 2 and sc.overall == 7.0
    assert sc.dimensions[N] == 7.0
