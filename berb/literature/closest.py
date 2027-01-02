"""Choose which papers the novelty check reads: the closest to a claim, by two models.

A reranker compares a paper with the claim as a whole; a decision model asks whether it meets
each criterion. Each finds overlaps that the other ranks low (tasks/model_selection_2026-12.md).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from berb.literature.novelty import JUDGED_PAPERS

if TYPE_CHECKING:
    from collections.abc import Sequence

    from berb.literature.models import Paper
    from berb.literature.novelty import Claim
    from berb.llm.client import LLMConfig

# Read on top of the decision model's choice. Each costs the judge about 500 tokens.
_FROM_RERANKER = 20
_DOCUMENT_CHARS = 2000


def closest_papers(
    llm_config: LLMConfig | None, decision_model: str, claim: Claim, papers: Sequence[Paper]
) -> list[Paper]:
    """The papers to judge against *claim*, closest first.

    Args:
        llm_config: The LLM client's own configuration, with the key.
        decision_model: Scores every paper against every criterion. Empty skips that.
        claim: What the papers are compared with.
        papers: All papers, in the order to keep where no model gives one.
    """
    from berb.llm.decisions import try_score_texts
    from berb.llm.rerank import try_rerank

    documents = [f"{p.title}. {p.abstract}"[:_DOCUMENT_CHARS] for p in papers]
    reranked = try_rerank(llm_config, " ".join((claim.text, *claim.criteria)), documents)
    order = range(len(papers)) if reranked is None else reranked
    scores = None
    if len(papers) > JUDGED_PAPERS:  # else all of them are read anyway
        questions = [
            f"Does the title or abstract in `text` say that the paper does this: {criterion}"
            for criterion in claim.criteria
        ]
        scores = try_score_texts(llm_config, decision_model, documents, questions)
    if scores is None:
        return [papers[i] for i in order[:JUDGED_PAPERS]]
    totals = [sum(answer) for answer in scores]
    by_criteria = sorted(range(len(papers)), key=lambda i: -totals[i])
    chosen = dict.fromkeys([*by_criteria[:JUDGED_PAPERS], *order[:_FROM_RERANKER]])
    return [papers[i] for i in chosen]
