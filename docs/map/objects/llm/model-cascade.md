---
type: object
cluster: llm
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/llm/model_cascade.py
---

# CascadingLLMClient (model cascade)

Tries a cheap model first and escalates only if a quality evaluator scores the answer below that rung's threshold (`berb/llm/model_cascade.py`, `CascadingLLMClient`). Off by default; enabled by `cascade.enabled` with at least one step.

## Why this shape

Its value rests entirely on the evaluator. The default one is a generic-failure heuristic (`_default_evaluator`), not a judge: it cannot tell a confident wrong answer from a right one. `get_stats()["cascade_exits"]` (zero-based step index to count) is the calibration measurement: everything at step 0 means too lenient; nothing before the last step means too harsh, and you pay twice.

## Shape

- A caller's `model=` is dropped, because it would defeat the cascade. Each rung then calls the base client with the rung's own model. The first answer that scores at least `min_score` is accepted; a rung that raises moves on to the next.
- A rung's `temperature` always wins over the caller's. A rung's `max_tokens` wins only when it is set. The fallback model gets the caller's values.
- If no rung is accepted: when the last rung answered, its answer is returned. Otherwise the `fallback_model` is tried, then the last rejected answer is returned, and with neither a `RuntimeError` is raised.
- `quick_eval_enabled=False` accepts the first rung that answers.
- The last rung should have `min_score=0.0` as an always-accept backstop.
- It is synchronous; the counters are guarded by a `threading.Lock`.
- `get_cascade_for_stage` suggests a cascade per stage, but the factory does not use it; it builds the steps from config.

## Connected to

- **joins:** [[llm-factory]] (wraps; `preflight` delegates to the wrapped client), [[smart-client-router]] (a rung's `model=` bypasses its routing), `berb/llm/registry.py`, `price_sorted_chain`.
- **looks-like-but-is-not:** the `fallback_models` chain inside [[llm-client]]. That handles errors, this handles quality. A rung names its model, so that chain is not used inside a rung.

## If you change this

- **Hits:** the `cascade` config section (`berb/config.py`, `CascadeStepConfig`), the factory in `berb/llm/__init__.py`, `tests/test_model_cascade.py`.
- **Hits:** cost and quality of every call when enabled, and `cost_report.json`, because each rung is a recorded call.
- **Does not hit:** anything when `cascade.enabled` is false, which is the default.
- **Watch:** the caller's `temperature` is ignored on rungs; the rung's value (default 0.7) always applies.

## Surfaces

| Surface | Role |
|---|---|
| config `cascade.*` | switch and steps |
| `get_stats` | the measurement; nothing in `berb/` calls it, so you must |

## See

- Source: `berb/llm/model_cascade.py`
