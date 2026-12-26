---
type: object
cluster: literature
universe: live
status: verified
verified: 2026-12-26 at bee1252
entity: berb/literature/retraction.py
---

# Retraction and paper-mill screens

Two integrity checks on cited or shortlisted papers: the lookup of retractions and expressions of concern (`berb/literature/retraction.py`, `resolve_retraction`) and tortured-phrase screening (`berb/literature/paper_mill.py`, `screen_text`).

## Why this shape

Advisory early, enforcing late. Stage 5 runs both on the shortlist and only writes findings files; nothing there can fail the stage. Stage 23 repeats the retraction lookup on cited papers and can fail the run, depending on `integrity.mode` (`berb/config.py`, `IntegrityConfig`): `draft` (the default) warns only, `submission` fails on blocking findings, `strict` fails closed. A finding can be acknowledged with `integrity.retraction_ack`.

## Shape

- Retraction: both CrossRef and OpenAlex are asked, with a 20 s timeout, and the worse answer wins. In CrossRef, `updated-by` is on the affected paper; `update-to` is on the notice and is not read. Withdrawals and removals are not counted as retractions (`_ADVERSE_TYPES`). If one is unreachable and the other reports nothing, the answer is `UNKNOWN` and is not cached. Other answers are cached for 30 days, keyed by DOI.
- An empty DOI returns `UNKNOWN` with no network call, so arXiv-only papers are never screened.
- Severity: a retraction blocks, an expression of concern warns. `berb/integrity/findings.py`, `gates` decides what a mode does with a severity; it treats an unknown mode as strict.
- Paper mill: phrases of 2 to 4 words from `berb/data/tortured_phrases.yaml`, matched literally, size cap 1 MB. A hit is a risk marker with advisory severity.
- Artifacts: `retraction_findings.json` and `paper_mill_findings.json` at stage 5; `retraction_findings.json` and `anchor_findings.json` at stage 23.

## Connected to

- **joins:** [[literature-stages]] (stage 5); [[citation-verify]] (stage 23 screens a citation by the DOI in `references.bib`, or else by the DOI of its `matched_paper`); `berb/literature/cache.py`; `berb/integrity/findings.py`, `Finding`.
- **looks-like-but-is-not:** `berb/integrity/eval/hidden_eval.py` (parked).

## If you change this

- **Hits:** stage 23 can newly fail runs when the severity or mode mapping changes (`berb/pipeline/stage_impls/_citations.py`, `_integrity_gates`).
- **Hits:** tests `tests/test_literature_retraction.py`, `tests/test_retraction_outage.py`, `tests/test_literature_paper_mill.py`, `tests/test_stage_citation_verify_retraction.py`.
- **Hits:** changing how an index is read: raise the version in the key built by `resolve_retraction`, or old answers stay for 30 days.
- **Hits:** editing the phrase file changes stage 5 outputs only.
- **Does not hit:** verification verdicts or search.

## See

- Source: `berb/literature/retraction.py`, `berb/literature/paper_mill.py`
