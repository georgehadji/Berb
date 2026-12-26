---
type: object
cluster: literature
universe: live
status: verified
verified: 2026-12-26 at bee1252
entity: berb/literature/verify.py
---

# Citation verification (`verify_citations`)

Checks every BibTeX entry against real APIs and labels it `verified`, `suspicious`, `hallucinated` or `skipped` (`berb/literature/verify.py`, `verify_citations`). One run calls it from three stages: 17, 22 and 23.

## Why this shape

LLM-written papers invent references, and the pipeline must not ship them. It must also not call a real paper invented because an API was down. So "hallucinated" is reserved for a positive finding of absence, and "skipped" means "not confirmed either way".

## Shape

- Status comes from title similarity: at least 0.80 is verified, 0.50 to 0.80 is suspicious, lower is no match. A DOI or arXiv id that exists but carries a different title is suspicious, never hallucinated.
- Layers, in order: DOI (CrossRef, or DataCite for arXiv and Zenodo DOIs), whose verdict is final; OpenAlex title search, where a match is final and a miss is provisional; arXiv id; and a title search through [[search-cascade]].
- If OpenAlex misses and no later layer gives an answer, the verdict is `skipped`, not `hallucinated`. `verify_by_title_search` gives no answer when any of its sources failed, unless it found a match.
- The whole pass has a 5 minute budget; entries left over are `skipped`.
- Cache: `~/.cache/berb/citation_verify/`, per user, no expiry. The key covers a version tag, title, DOI and arXiv id (`_cache_key`). `hallucinated` is never written to disk, only remembered in the process for 30 minutes (`_MISS_TTL_SEC`). `skipped` is not stored.
- `filter_verified_bibtex` keeps `skipped` entries.

## Call sites

| Stage | What it does with the report |
|---|---|
| 17 `PAPER_DRAFT` | `berb/pipeline/stage_impls/_paper_writing.py`, `_execute_paper_draft`: drops hallucinated entries, and offers the draft only papers whose key is still in the bibliography. It does not pass the Semantic Scholar key. |
| 22 `EXPORT_PUBLISH` | `berb/pipeline/stage_impls/_export.py`, `_execute_export_publish`: any hallucinated entry, or a citation key with no entry, fails the export with `E22_EXPORT_FAIL`. If the verifier itself raises, the export goes on without this gate. |
| 23 `CITATION_VERIFY` | `berb/pipeline/stage_impls/_citations.py`, `_execute_citation_verify`: full report; retraction and anchor gates by `integrity.mode`; LLM relevance score, drop below 0.5, cap at 60; keep the original bibliography if over half would be stripped; prune uncited entries. |

## Connected to

- **owns:** the verdict rules and the verification cache.
- **joins:** [[paper-model]] (`matched_paper`), [[search-cascade]] (last layer), [[advisory-screens]] (stage 23 gate), [[literature-stages]] (source of `references.bib`), `berb/pipeline/hallucination_detector.py` (treats this as the earlier pass).
- **looks-like-but-is-not:** `berb/pipeline/citation_verification.py`, `CitationVerifier`. The command `berb verify-citations` uses that class (`berb/commands/claude_scholar.py`, `cmd_verify_citations`), not this module.
- **looks-like-but-is-not:** the `citation_verify` entry in `berb/literature/cache.py`, which nothing reads.

## If you change this

- **Hits:** what stages 17, 22 and 23 keep, and whether the run fails at 22 or 23.
- **Hits:** changing what a verdict means: raise `_CACHE_VERSION`, or old verdicts stay in every user's cache for good.
- **Hits:** `matched_paper`: stage 23 takes the DOI for its retraction check from there when the entry in `references.bib` has none. The DOI and arXiv layers do not set it.
- **Hits:** tests `tests/test_berb_citation_verify.py`, `tests/test_berb_citation_resolve.py`, `tests/test_stage_citation_verify_anchors.py`, `tests/test_stage_citation_verify_retraction.py`, `tests/test_literature_failure_signals.py`.
- **Does not hit:** how search ranks or collects papers. The reverse is not true: a change in search does reach the last layer here.

## See

- Source: `berb/literature/verify.py`, `berb/pipeline/stage_impls/_citations.py`
