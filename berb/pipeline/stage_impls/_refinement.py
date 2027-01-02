"""Stage 18/19 glue for the score-gated revision loop (berb/review/refinement.py).

The decision logic is pure and lives in ``berb.review.refinement``; this module
only adapts it to stage I/O: build the persona-subset ensemble, (de)serialise
reviews, and supply the guard. Every entry point fails open: ``None`` means the
caller should run the legacy single-pass path.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from berb.config import RCConfig, RefinementConfig
from berb.integrity.findings import Finding, Severity
from berb.integrity.revision_guard import bracket_cite_keys, conserved_tokens
from berb.pipeline._domain import is_numerical_study
from berb.pipeline._io_helpers import _find_prior_file, _read_prior_artifact
from berb.review.ensemble import (
    AutomatedReviewerEnsemble,
    Decision,
    MetaReview,
    Review,
    ReviewDimension,
    numerical_study_personas,
    personas_by_id,
)
from berb.review.refinement import RefinementResult, ScoreCard, refine, scorecard

logger = logging.getLogger(__name__)

_MAX_DIRECTIVES = 12


def build_ensemble(llm: Any, rcfg: RefinementConfig, topic: str = "") -> AutomatedReviewerEnsemble:
    choose = numerical_study_personas if is_numerical_study(topic) else personas_by_id
    return AutomatedReviewerEnsemble(
        llm_client=llm,
        personas=choose(rcfg.loop_personas),
        model=rcfg.reviewer_model or None,
    )


def review_text(
    ensemble: AutomatedReviewerEnsemble, text: str, source: Path
) -> tuple[ScoreCard, list[Review], MetaReview]:
    """Run the ensemble on *text* (sync wrapper; stages are synchronous)."""
    reviews = asyncio.run(ensemble.review_paper(source, paper_text=text))
    meta = ensemble.area_chair_decision(reviews)
    return scorecard(reviews, meta), reviews, meta


def reviews_to_directives(reviews: Sequence[Review]) -> str:
    """Reviewer weaknesses and questions as a revision directive list."""
    items: list[str] = []
    for r in reviews:
        if not r.available:
            continue
        items += [f"[{r.reviewer_name}] {w}" for w in r.weaknesses]
        items += [f"[{r.reviewer_name}] (question) {q}" for q in r.questions_for_authors]
    if not items:
        return ""
    body = "\n".join(f"- {i}" for i in items[:_MAX_DIRECTIVES])
    return f"Reviewer feedback to address:\n{body}\n"


def reviews_to_json(card: ScoreCard, reviews: Sequence[Review]) -> str:
    rows = [
        {**dataclasses.asdict(r), "scores": {d.value: s for d, s in r.scores.items()}}
        for r in reviews
    ]
    return json.dumps({"scorecard": card.to_dict(), "reviews": rows}, indent=2, default=str)


def reviews_from_json(text: str) -> tuple[ScoreCard, list[Review]] | None:
    """Inverse of :func:`reviews_to_json`; ``None`` if absent or malformed."""
    try:
        data = json.loads(text)
        sc = data["scorecard"]
        card = ScoreCard(
            overall=float(sc["overall"]),
            dimensions={ReviewDimension(k): float(v) for k, v in sc["dimensions"].items()},
            n_real=int(sc["n_real"]),
        )
        reviews = [
            Review(
                **{
                    **row,
                    "scores": {ReviewDimension(k): int(v) for k, v in row["scores"].items()},
                    "decision": Decision(row["decision"]),
                }
            )
            for row in data["reviews"]
        ]
        return card, reviews
    except (ValueError, KeyError, TypeError):
        return None


def bib_keys(run_dir: Path) -> frozenset[str]:
    """Cite keys of the run's bibliography; empty if none can be read."""
    text = _read_prior_artifact(run_dir, "references.bib") or ""
    if not text:
        return frozenset()
    from berb.literature.verify import parse_bibtex_entries

    return frozenset(e["key"] for e in parse_bibtex_entries(text) if e.get("key"))


def make_guard(
    known_keys: frozenset[str], rcfg: RefinementConfig
) -> Callable[[str, str], Sequence[Finding]]:
    """Loop guard: dropped citation keys become BLOCK vetoes, numbers stay WARN."""

    def guard(before: str, after: str) -> Sequence[Finding]:
        findings = conserved_tokens(before, after, known_keys=known_keys or None)
        if not rcfg.veto_on_dropped_citations:
            return findings
        return [
            dataclasses.replace(f, severity=Severity.BLOCK)
            if f.message.startswith("citation key")
            else f
            for f in findings
        ]

    return guard


def run_refinement_loop(
    *,
    draft: str,
    run_dir: Path,
    stage_dir: Path,
    llm: Any,
    config: RCConfig,
    revise_once: Callable[..., str],
    postprocess: Callable[[str], str] = lambda t: t,
    review_context: str = "",
) -> RefinementResult | None:
    """Run the loop, or return ``None`` when it cannot (caller does one plain pass).

    *review_context* (stage 18's experiment evidence) is appended to every text
    the ensemble scores, so candidates are scored on the same input as the
    stage-18 baseline. It never enters the revised paper.
    """
    rcfg = config.writing.refinement
    source = run_dir / "stage-17" / "paper_draft.md"
    try:
        ensemble = build_ensemble(llm, rcfg, config.research.topic)
        baseline: tuple[ScoreCard, list[Review]] | None = None
        saved = _find_prior_file(run_dir, "reviews.json")
        if saved is not None and saved.exists():
            baseline = reviews_from_json(saved.read_text(encoding="utf-8"))
        if baseline is None:
            card, reviews, _ = review_text(ensemble, draft + review_context, source)
            baseline = (card, reviews)
        if baseline[0].n_real == 0:
            logger.info("Stage 19: refinement baseline has no real review; single pass")
            return None

        known_keys = bib_keys(run_dir)
        inner_guard = make_guard(known_keys, rcfg)
        dropped: list[str] = []

        def guard(before: str, after: str) -> Sequence[Finding]:
            findings = inner_guard(before, after)
            dropped[:] = [f.locator for f in findings if f.severity is Severity.BLOCK]
            return findings

        def revise(text: str, reviews: Sequence[Review]) -> str:
            directives = reviews_to_directives(reviews)
            if keep := sorted(bracket_cite_keys(text) & known_keys):
                directives += (
                    "Every one of these citations must still appear in the revised paper: "
                    + ", ".join(f"[{k}]" for k in keep)
                    + "\n"
                )
            if dropped:
                directives += (
                    "The previous revision was REJECTED because it dropped: "
                    + ", ".join(f"[{k}]" for k in dropped)
                    + "\n"
                )
            return postprocess(revise_once(text, directives, strict=True))

        def review(text: str) -> tuple[ScoreCard, list[Review]]:
            card, reviews, _ = review_text(ensemble, text + review_context, source)
            return card, reviews

        result = refine(
            draft,
            baseline,
            revise=revise,
            review=review,
            guard=guard,
            max_rounds=rcfg.max_rounds,
            epsilon=rcfg.epsilon,
        )
    except Exception:  # noqa: BLE001 - fail open to the legacy single pass
        logger.warning("Stage 19: refinement loop unavailable; single pass", exc_info=True)
        return None
    log = {
        "baseline": baseline[0].to_dict(),
        "final": result.best_score.to_dict(),
        "rounds": [r.to_dict() for r in result.rounds],
    }
    (stage_dir / "revision_log.json").write_text(json.dumps(log, indent=2), encoding="utf-8")
    return result
