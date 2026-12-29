---
type: object
cluster: literature
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/pipeline/stage_impls/_literature.py
---

# Literature stages (3-6): strategy, collect, screen, extract

Stages `SEARCH_STRATEGY`, `LITERATURE_COLLECT`, `LITERATURE_SCREEN` and `KNOWLEDGE_EXTRACT` in one module, `berb/pipeline/stage_impls/_literature.py`. The chain is `problem_tree.md`, then `search_plan.yaml` with `queries.json`, then `candidates.jsonl` (with `references.bib` and `search_meta.json`), then `shortlist.jsonl`, then `cards/`.

## Why this shape

Each stage has a fallback for a missing LLM or a dead network, so the chain always produces files. The `real_search` flag in `search_meta.json` is what keeps that honest: it is True only if the academic search returned papers, and stage 5 checks it.

## Stage 3, strategy (`_execute_search_strategy`)

It writes the search plan, `sources.json` and `queries.json`. The queries file holds the queries and a `year_min` (default 2020).

## Stage 4, candidate ladder (`_execute_literature_collect`)

1. Academic search through [[search-cascade]], 40 results per query, with up to 3 expansion rounds (`_MAX_EXPANSION_ROUNDS`). A round that adds fewer than 3 new papers stops the expansion.
2. Uploaded PDFs, always included ([[pdf-ingestor]]).
3. The seminal-paper library (`berb/data/__init__.py`, `load_seminal_papers`).
4. LLM-invented candidates, only if the list is still empty.
5. Optional web search (`berb/web/agent.py`, `WebSearchAgent`), when `web_search.enabled`.
6. Placeholder rows (`is_placeholder: true`), at least 20, if the list is still empty.

It then removes stage 16's merged copies of its files (see [[contract]]) and writes `references.bib` from the BibTeX the search returned. Only when the search returned none does it build entries from the candidate rows.

## Stage 5, screen (`_execute_literature_screen`)

- Fails immediately when `real_search` is False, even if uploaded papers exist.
- Keyword pre-filter: at least 1 topic keyword. If it drops everything it is skipped.
- LLM relevance and quality screen. Below 15 rows (`_MIN_SHORTLIST`) the shortlist is padded from the candidates with made-up scores, marked "Template screened entry" or "Supplemented to meet minimum shortlist". Those scores are not measurements.
- Advisory retraction and tortured-phrase screens run on the shortlist and never fail the stage ([[advisory-screens]]).
- It is a gate stage, so it blocks for approval unless auto-approve is set ([[stage]]).
- A failure here ends the run. The comment in the code about rolling back through `GATE_ROLLBACK` does not describe what the runner does.

## Stage 6, extract (`_execute_knowledge_extract`)

It reads the shortlist in batches of 5, skips a batch that fails, removes duplicate titles, and writes one file per card. If no card was extracted it writes template cards marked "Template method summary". On OpenRouter it uses its own fast client instead of the one it was given (see [[llm-client]]).

## Connected to

- **owns:** the candidate ladder and the `real_search` flag.
- **joins:** [[search-cascade]], [[pdf-ingestor]], [[advisory-screens]], [[executor]] (output validation), and stage 16, which writes merged copies of these files: with the papers closest to the hypotheses ([[novelty]]), and with missing papers it looked up (`berb/literature/targeted.py`, `resolve_hints`, behind `writing.targeted_citations.enabled`).
- **looks-like-but-is-not:** `berb/pipeline/optimization_integration/literature_integration.py` (parked).

## If you change this

- **Hits:** the row keys of `candidates.jsonl`, read by stage 5, by [[novelty]] in stage 8 (`berb/pipeline/stage_impls/_synthesis.py`), and by stages 16 and 17 (`berb/pipeline/stage_impls/_paper_writing.py`, `_execute_paper_draft`) for citable keys and abstracts.
- **Hits:** `references.bib`, the source for [[citation-verify]] in stages 17, 22 and 23. A paper without an entry there cannot be cited in the draft.
- **Hits:** tests `tests/test_literature_expansion.py`, `tests/test_berb_literature.py`, `tests/test_targeted.py`, `tests/test_berb_executor.py`.
- **Does not hit:** verdict rules or ranking rules; those are [[citation-verify]] and [[search-cascade]].

Checked against the working tree, which had uncommitted edits to `tests/test_berb_executor.py`.

## See

- Source: `berb/pipeline/stage_impls/_literature.py`
