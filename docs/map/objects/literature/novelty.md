---
type: object
cluster: literature
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/literature/novelty.py
---

# Novelty check

`berb/literature/novelty.py`, `check_novelty` scores how much the generated hypotheses overlap existing work. It is called at the end of stage 8 (`berb/pipeline/stage_impls/_synthesis.py`, `_execute_hypothesis_gen`) and writes `novelty_report.json`.

## Why this shape

Non-blocking: the stage wraps it in `try/except` and only logs. The report advises (`proceed`, `differentiate`, `abort`, or `proceed_with_caution`), but nothing in `berb/` reads `novelty_report.json` or its recommendation. It is written, logged, and named in the output of `berb literature`. Even `abort` changes nothing.

## Shape

- Searches again through [[search-cascade]] (15 results per query, at most 5 queries) using queries built from the topic and hypotheses, then keyword-scores titles and abstracts against a threshold of 0.25. It also scores the already collected `candidates.jsonl` rows.
- `search_coverage` is `insufficient` (nothing retrieved and nothing seen), `partial` (fewer than 5) or `full`. Insufficient coverage with no hits gives the assessment `insufficient_data` instead of a misleading perfect score.
- Optional Perplexity grounding, only if `perplexity.enabled`: if it says "not novel" with confidence 0.6 or more, a `proceed` is downgraded to `differentiate`.

## Connected to

- **joins:** [[search-cascade]], [[literature-stages]] (candidates input), stage 8.
- **looks-like-but-is-not:** the claim checks in `berb/integrity/`; this is topic-level overlap, not claim verification.

## If you change this

- **Hits:** `tests/test_berb_novelty.py`; the log line in `_execute_hypothesis_gen`, which reads `novelty_score`, `assessment` and `recommendation`.
- **Does not hit:** stage success; a failure here never fails stage 8.

## See

- Source: `berb/literature/novelty.py`
