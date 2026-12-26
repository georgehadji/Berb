---
type: object
cluster: llm
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/llm/smart_client.py
---

# SmartLLMClient and NadirClawRouter

A wrapper around a base client (`berb/llm/smart_client.py`, `SmartLLMClient`) that, per config, routes each prompt to a cheap, mid or premium model, compacts the context, and tracks tokens. The router is `berb/llm/nadirclaw_router.py`, `NadirClawRouter`, the only live router.

## Why this shape

The wrapper only intercepts `chat`, which delegates to `_complete_sync`: classify the last user message, pick a model, optimize the messages, call the base client, track tokens, estimate cost. `complete` is a thread-offloaded async door that returns the extra metadata.

## Shape

- Created only if `nadirclaw.enabled` or `token_tracking.enabled`; both are off by default. The router exists only when `nadirclaw.enabled`.
- An explicit `model=` from the caller skips routing.
- With no router and no `model=`, it fills in the primary model itself. So the base client ALWAYS receives an explicit model, and its `fallback_models` chain is never used while this wrapper is on. See [[llm-client]].
- Tiers are simple, mid and complex, from `ComplexityClassifier`, with default thresholds 0.3 and 0.7. Default models come from `registry.resolve` for the tasks `fast`, `literature` and `writing`, not from literals; the complex tier deliberately avoids the "reasoning" model.
- The router caches selections per prompt.
- `ContextOptimizer` removes duplicate system prompts and compacts whitespace and JSON. It rewrites the messages sent to the model.
- `estimated_cost` uses fixed rates and is unrelated to the real spend in [[cost-tracker]].
- `preflight` delegates to the base client.
- Wrapping a pre-built `base_client` preserves multi-provider failover and ACP.

## Connected to

- **owns:** the routing decision, context compaction, and the optional `berb/utils/token_tracker.py`, `TokenTracker`, which writes its own database.
- **joins:** [[llm-factory]] (builds it), [[llm-client]] (delegate), `berb/llm/registry.py`, `resolve` (tier defaults), [[model-cascade]] (may sit on top of it).
- **looks-like-but-is-not:** docstrings in `berb/reasoning/` mention `SmartLLMClient`, but that package does not import it.

## If you change this

- **Hits:** every stage call when routing or tracking is on; `tests/test_smart_client_seam.py`.
- **Hits:** the task names `fast`, `literature` and `writing` in `berb/llm/registry.py`: renaming one breaks the router at import time, because it resolves them at module level.
- **Hits:** quality, not just cost: `ContextOptimizer` changes prompt text.
- **Does not hit:** `cost_report.json`; that comes from `_record_llm_cost` in [[llm-client]].

## Surfaces

| Surface | Role |
|---|---|
| config `nadirclaw.*`, `token_tracking.*` | switches |
| `get_tracking_summary` | nothing in `berb/` calls it |

## See

- Source: `berb/llm/smart_client.py`, `berb/llm/nadirclaw_router.py`
