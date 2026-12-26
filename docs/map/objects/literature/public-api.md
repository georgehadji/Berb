---
type: object
cluster: literature
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/literature/__init__.py
---

# berb.literature public API and the modules behind it

`from berb.literature import ...` is a supported contract, decided 2026-09-02 (root `CLAUDE.md`). `scripts/check_reachability.py`, `PUBLIC_API_PACKAGES` makes the modules behind `__all__` entry points, and `tests/test_public_api_contract.py` asserts that every name resolves. Exports are lazy (`berb/_lazy.py`, `lazy_exports`), so importing the package does not load arxiv, httpx or the LLM client.

## Why this shape

Much of `__all__` is not used by the pipeline. It is a published surface, so internally unused code is not reported dead. That makes "exported" and "wired" different questions.

## Which modules are actually wired

All of these live in `berb/literature/`.

| Module | Wired by |
|---|---|
| `search`, `models`, `verify`, `retraction`, `paper_mill`, `pdf_ingestor`, `novelty`, `cache`, `_rate_limiter` | pipeline stages; see the other cards |
| `targeted` (not in `__all__`) | stage 16, `berb/pipeline/stage_impls/_paper_writing.py`, `_resolve_citation_hints` |
| `perplexity_search` | `search`, lazily |
| `arxiv_client`, `semantic_scholar`, `openalex_client` | `search`, and `berb/trends/feeds.py` |
| `zotero_integration` | `berb/commands/claude_scholar.py`; the command line path was not traced |
| `citation_classifier`, `evidence_map`, `citation_graph`, `section_analysis`, `structured_notes`, `recency_filter`, `multimodal_search` | nothing in `berb/` outside this package; live only by contract |
| `fs_processor`, `fs_query` | `berb/pipeline/optimization_integration/literature_integration.py` (its package is parked) and `berb/benchmarks/performance_suite.py` |
| `grey_search`, `searxng_client`, `full_text`, `specification`, `trends` | no one; parked in `.reachability-allowlist` with revisit date 2026-12-01, strike 1 |

## Collisions inside the contract

- Two `Paper` classes, in `models` and `citation_graph`; the second is exported as `CitationGraphPaper`.
- Two `PaperCitationProfile` classes, in `citation_classifier` and `section_analysis`; the second is exported as `SectionPaperCitationProfile`.
- `berb/writing/citation_engine.py` is parked separately; `berb/literature/models.py` is the wired BibTeX path.

## If you change this

- **Hits:** external importers; `tests/test_public_api_contract.py`; the dead-code ratchet in CI.
- **Hits:** deleting a module that is live only by contract needs a product decision, not just a green gate.
- **Does not hit:** pipeline behaviour, for the contract-only and parked modules.

## See

- Source: `berb/literature/__init__.py`, `.reachability-allowlist`
- The other card with this name: [berb.llm public API](../llm/public-api.md)
