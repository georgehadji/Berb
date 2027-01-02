---
type: object
cluster: literature
universe: live
status: verified
verified: 2026-12-29 at 4561a1f
entity: berb/literature/novelty.py
---

# Novelty check

`berb/literature/novelty.py`, `check_novelty` answers one question per hypothesis: has a published paper already done this? Stage 8 calls it before the falsification critic (`berb/pipeline/stage_impls/_synthesis.py`, `_check_novelty`) and writes `novelty_report.json` for programs and `closest_work.md` for people.

This card was checked with uncommitted edits to `berb/literature/novelty.py`, `berb/pipeline/_io_helpers.py`, `berb/pipeline/_prompt_helpers.py` and the stage files named below.

## Why this shape

- The model reads, the code decides. A model copies the sentence that proves each criterion. `_verified_quotes` drops a quote that is not in the title or abstract, and `_overlap` derives the verdict from the quotes that remain.
- Whole hypotheses have up to several hundred words, so matching them against abstracts found nothing. The check compares one-sentence claims instead.
- Non-blocking: a crash is logged and stage 8 still succeeds. A refusal at the spending limit is raised, so that a resumed run checks the hypotheses.
- Only `full` triggers a rewrite, because `partial` can rest on one criterion that many papers meet.

## Shape

1. One model call reduces every hypothesis to a `Claim`: one sentence, 2 to 4 criteria, 6 queries of 2 to 4 words.
2. At most 18 queries go through [[search-cascade]] (`RESULTS_PER_QUERY` results from each source). arXiv needs every word of a query of up to 4 words, and gets the plain query if that finds nothing. On 9 known papers (2027-01-02), two queries of 4 to 6 words found 2 in OpenAlex and none in arXiv; short ones found 8 in each, but they were written by someone who knew the papers. The papers join those already in `candidates.jsonl`.
3. Per claim, `berb/literature/closest.py`, `closest_papers` chooses what one model call judges: the 40 papers that the decision model (`berb/llm/decisions.py`) scores highest on the criteria, and the first 20 of `berb/llm/rerank.py`, `try_rerank`. Without the decision model (`models.decisions: false`, too little money, or a failed call) it is the first 40 of the reranker, and without that the first 40 by keywords.
4. The judge also names the 5 nearest papers that meet no criterion, with how each differs (`NoveltyVerdict.closest`). They never change the verdict.
5. With `research.novelty_rounds: 2` or `3` (default 1) a claim that is not `full` is searched again (`_search_again`): the model writes up to 4 queries in the words of the closest papers, and only new papers are judged, next to the closest ones. It ends when no paper of the round meets a criterion, when there is no new query or paper, or at `MAX_ROUNDS`. `searches` in the report says how many there were. Each round is one call for queries and one for the judge, for each hypothesis.
6. The judge is the `review` model when `models.by_stage` is on, else the model of stage 8. If the review model fails, the stage's model is asked once.

| Verdict | Meaning |
|---|---|
| `full` | One paper has a verified quote for every criterion. |
| `partial` | A paper has some of them, or the web search names an overlap. |
| `none` | The search found papers, they were judged, and none meets a criterion. Read the closest papers before calling the claim new. |
| `unknown` | Not checked: no model, no search result, or a failed or unreadable reply, or one that names no paper at all. On 2027-01-02 a model gave that reply for 11 of 11 topics. Never treat it as novel. |

Perplexity (`find_web_overlaps`) runs only if `perplexity.enabled`. Its reasons have no quote to check, so it can never give `full`.

## Who uses the result

- **Stage 8** rewrites a `full` hypothesis once (`revise_covered`) and checks the new text against the same papers plus a new search. It keeps the rewrite only if that check gives `partial` or `none`; otherwise the original stays `full`.
- **Stages 9, 16 and 17** get `closest_work.md` in their prompt (`_build_context_preamble`, `include_closest_work`), wrapped as untrusted, with rules for each verdict. Stage 9 is also asked to use the closest method as a baseline.
- **Stage 16** adds the quoted papers to its own copies of `candidates.jsonl` and `references.bib` (`berb/pipeline/stage_impls/_paper_writing.py`, `_merge_closest_work`), at most `CLOSEST_PAPERS` per hypothesis. A paper that only the web search named is not added, because nothing confirms that it exists.
- The files are read from the directory of the current `hypotheses.md` (`_read_beside_hypotheses`), so a report on hypotheses that a PIVOT dropped is not used.

## Connected to

- **joins:** [[search-cascade]], [[literature-stages]] (candidates input), stage 8.
- **shares:** `_split_hypotheses` with the falsification critic of stage 8, `closest_papers` with the topic finder, `try_rerank` with stage 5, and `berb/integrity/anchors.py`, `normalize_text`, with the citation anchors. It shares `quote_in_text` there and the JSON readers of `berb/utils/model_json.py` with the topic finder.
- **looks-like-but-is-not:** `novelty_score` in `berb/trends/`, `berb/presets/` and the export stage. Those are unrelated numbers.

## If you change this

- **Hits:** `tests/test_berb_novelty.py`. The check makes one model call plus one per hypothesis before the critic of stage 8, and up to three more per rewrite, which matters to tests that script the replies.
- **Hits:** `_split_hypotheses`: the critic replaces the text it returns inside `hypotheses.md`, so the text must stay verbatim. The rewrite of a covered hypothesis relies on the same thing.
- **Does not hit:** stage success; a failure here never fails stage 8, except at the spending limit.

## See

- Source: `berb/literature/novelty.py`
- Plan and what comes next: `tasks/novelty_check_plan.md`
