---
type: object
cluster: literature
universe: live
status: verified
verified: 2026-12-26 at bee1252
entity: berb/literature/models.py
---

# Paper and Author

Frozen dataclasses for one search hit: `berb/literature/models.py`, `Paper` and `Author`. A `Paper` carries ids, venue, citation count and `source`, and builds its own `cite_key` and BibTeX.

## Why this shape

One union record for all sources, so search, dedup, BibTeX and verification share a type. Pipeline artifacts are plain dictionaries: stage 4 turns a `Paper` into JSON with `to_dict` and into BibTeX with `to_bibtex`, and later stages read `candidates.jsonl`, not `Paper`.

## Shape

- Fields: `paper_id`, `title`, `authors`, `year`, `abstract`, `venue`, `citation_count`, `doi`, `arxiv_id`, `url`, `source`, `_bibtex_override`.
- `cite_key` is surname, year, keyword: the ASCII-folded surname of the first author (`anon` if none), the year or `0000`, and the first title word over 3 letters that is not a stopword. Two papers can get the same key; how each stage handles that is not carded here.
- `source` is a free string. The comment lists only `semantic_scholar` and `arxiv`, but `openalex`, `upload`, `seminal_library` and Perplexity also appear in the pipeline.

## Connected to

- **owns:** the cite-key rule that BibTeX, the paper text and [[citation-verify]] all rely on.
- **joins:** [[search-cascade]], [[citation-verify]] (`matched_paper`), `berb/literature/targeted.py`, `merge_bibtex` (stage 16), `berb/web/scholar.py`, `to_literature_paper`, `berb/benchmarks/performance_suite.py`.
- **looks-like-but-is-not:** `berb/literature/citation_graph.py`, `Paper`, a second, different class; the public API exports it as `CitationGraphPaper` ([public API](public-api.md)). `PaperCitationProfile` also exists in two modules.

## If you change this

- **Hits:** the `cite_key` format: every `references.bib`, every `\cite{}` key, and the artifacts of existing runs. The keys of `to_dict` feed the readers of `candidates.jsonl`.
- **Hits:** adding a field: the search cache drops it silently on the way back, because `berb/literature/search.py`, `_dicts_to_papers` rebuilds a `Paper` field by field. `berb/literature/verify.py`, `_read_cache` also rebuilds one by hand.
- **Hits:** `tests/test_berb_literature.py`.
- **Does not hit:** dictionary rows that never pass through `Paper`, such as uploaded PDFs and the seminal library.

## See

- Source: `berb/literature/models.py`
