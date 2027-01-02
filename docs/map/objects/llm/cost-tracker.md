---
type: object
cluster: llm
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/llm/cost_tracker.py
---

# CostTracker (real spend accounting)

Process-wide singleton (`berb/llm/cost_tracker.py`, `get_cost_tracker`) that records one `CostEvent` per LLM call and reports totals by stage, phase, purpose and node. The runner writes the result to `cost_report.json` in the run directory.

## Why this shape

Attribution travels by `contextvars`, not arguments: [[runner]] wraps each stage in `stage_attribution`, and `berb/llm/client.py`, `_record_llm_cost` reads `current_attribution` at the client's single choke point. Context variables survive `asyncio.to_thread`, so stage bodies in worker threads inherit the right stage.

## Shape

- A cost above zero reported by the provider wins over the price table (`berb/llm/pricing.py`, `PricingTable`).
- A model with no price is recorded at 0 dollars, warned about once, and listed in the report under `unpriced_models`.
- `reserve` refuses a call that could pass the spending limit, and every later call too. An optional step asks `can_afford` first, which refuses nothing and can keep money back for later stages.
- Recording failures are swallowed: a broken tracker never fails a call.
- The singleton outlives a run in the same process. `execute_pipeline` resets it only when called with `reset_cost_tracker`.
- Not recorded: ACP calls (`berb/llm/acp_client.py`).
- `berb/logging_setup.py` reads `current_attribution` to stamp the stage on log records.
- The stage 12 tree search attributes cost per node with `node_attribution`, and its budget counts only what was spent since the search began (`berb/experiment/search/runner.py`, `SearchRunner`).

## Connected to

- **owns:** the cost numbers that matter.
- **joins:** [[llm-client]] (writes), [[runner]] (attribution and report), `berb/llm/pricing.py`, `berb/llm/deep_query_client.py` (records here too), `berb/pipeline/stage_impls/_execution.py` (passes the tracker to the search).
- **looks-like-but-is-not:** `berb/llm/smart_client.py`, `_estimate_cost`, a fixed-rate guess per response.
- **looks-like-but-is-not:** `berb/metrics/reasoning_cost_tracker.py`, `get_cost_tracker`, a different tracker with the same function name, re-exported by `berb/metrics/__init__.py`.

## If you change this

- **Hits:** readers of `cost_report.json`, such as `berb/report.py`; `berb/logging_setup.py`; the stop condition of the stage 12 search; `tests/test_cost_accounting.py`.
- **Hits:** adding a provider client: it must record its cost here, or its spend is invisible.
- **Does not hit:** model routing; nothing reads the tracker to choose a model.

Checked against the working tree, which had uncommitted edits to `berb/pipeline/stage_impls/_execution.py`.

## Surfaces

| Surface | Role |
|---|---|
| `cost_report.json` | per-run output, written by the outermost call only |
| `berb/report.py` | reads that file |

## See

- Source: `berb/llm/cost_tracker.py`
