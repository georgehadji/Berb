---
type: object
cluster: literature
universe: live
status: verified
verified: 2026-12-26 at bee1252
entity: berb/literature/search.py
---

# Search cascade (OpenAlex, Semantic Scholar, arXiv, Perplexity top-up)

`berb/literature/search.py`, `search_papers` and `search_papers_multi_query` query three free academic APIs, merge, deduplicate and rank. Every academic search by the pipeline stages goes through one of the two; the optional web search of stage 4 is separate code.

## Why this shape

Sources run in the order OpenAlex, Semantic Scholar, arXiv: the most generous rate limit first, arXiv last. A paid Perplexity search is a backstop, not a fourth source: it runs for one query only, when the free cascade under-delivers.

## Shape

- Per source: the client call, a cache write, then a fixed sleep (0.5 s after OpenAlex, 1.0 s after Semantic Scholar). The multi-query form also waits 1.5 s between queries.
- `_deduplicate` matches on DOI, then arXiv id, then normalised title; the higher `citation_count` wins.
- Rank is `citation_count`, times 1.1 for a top-tier venue name (`_venue_boost_factor`), then year. `year_max` drops later work; a paper with year 0 is never dropped.
- The Perplexity top-up runs when fewer than `perplexity_min_candidates` (default 10) survive, or when at least `perplexity_min_failed_sources` (default 2) failed. Stage 4 enables it on round 0 only, and only if `perplexity.enabled`.
- Failure signal: the clients take `raise_on_failure`, default False, in which case they return an empty list. `search_papers` passes True, so a failed source raises, falls back to the cache and is counted as failed.
- Cache (`berb/literature/cache.py`): `.berb_cache/literature/` under the current directory; entries live 1 day for arXiv and 3 days for the other two (`_SOURCE_TTL`), capped at 2 GiB. Empty results are never written, and the cache is read only when a source fails.
- Clients: `berb/literature/openalex_client.py`, `berb/literature/semantic_scholar.py`, `berb/literature/arxiv_client.py`. The last two each have a circuit breaker.

## Connected to

- **owns:** the dedup and ranking rules, and the use of the search cache.
- **joins:** [[paper-model]] (`Paper`), [[literature-stages]] (stage 4), [[novelty]] (stage 8), [[citation-verify]] (last lookup layer), `berb/literature/perplexity_search.py` (imported lazily).
- **looks-like-but-is-not:** `berb/trends/feeds.py` calls the three clients directly, not this module, and so keeps the default `raise_on_failure=False`.
- **looks-like-but-is-not:** `berb/literature/searxng_client.py` and `berb/literature/grey_search.py` are parked and never called.

## If you change this

- **Hits:** `search_papers_multi_query`: stage 4 and the novelty check.
- **Hits:** `search_papers`: citation verification (`berb/literature/verify.py`, `verify_by_title_search`), the repair of missing citations at stage 22 (`berb/pipeline/stage_impls/_citations.py`, `_resolve_missing_citations`), and the targeted lookups of stage 16 (`berb/literature/targeted.py`, `resolve_hints`). Stage 16 names its sources itself (`berb/pipeline/stage_impls/_paper_writing.py`, `sources=("openalex", "semantic_scholar")`), so a new default source does not reach it.
- **Hits:** adding a source needs a client that supports `raise_on_failure`, a branch in `search_papers`, and an entry in `_DEFAULT_SOURCES`. An entry in `_SOURCE_TTL` is optional; without one, results are kept for 7 days (`_TTL_SEC`). A source name without a branch only logs a warning. The Perplexity top-up starts when 2 sources fail (`perplexity_min_failed_sources`), a number chosen for three sources.
- **Hits:** tests `tests/test_berb_literature.py`, `tests/test_berb_cache.py`, `tests/test_literature_expansion.py`, `tests/test_literature_failure_signals.py`.
- **Does not hit:** retraction lookups. They use separate HTTP code and share only the cache module.

## Surfaces

| Surface | Role |
|---|---|
| `berb run` stages 4, 8, 16, 17, 22, 23 | consumers |
| `berb literature` (stages 1-8) | same path |

## See

- Source: `berb/literature/search.py`
