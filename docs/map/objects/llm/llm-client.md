---
type: object
cluster: llm
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/llm/client.py
---

# LLMClient (and MultiProviderLLMClient)

The one real HTTP caller (`berb/llm/client.py`, `LLMClient`), with retry, a model fallback chain, a circuit breaker and an optional rate limiter. `MultiProviderLLMClient` in the same file fails over across several providers' clients.

## Why this shape

Everything above it (smart client, cascade) is a wrapper exposing the same `chat` and `config` seam, so `chat` is the stable contract. Fallback is a model chain, the primary model followed by `fallback_models` (`_model_chain`); an explicit `model=` skips the chain. `_raw_call` is the single choke point: both the OpenAI wire path and the Anthropic adapter path end in `_record_llm_cost`, so cost is recorded exactly once per attempt.

## Shape

- Order inside `chat`: rate limit, stage token cap, prepend `system`, loop over models, then `_call_with_retry` (backoff, transient-400 detection, circuit breaker).
- It refuses an image sent to a catalogued text-only model before any spend; see [[vision]].
- `cached_prefix` folds into the system message, with provider cache control only for models that need it (`_apply_cached_prefix`).
- `strip_thinking=True` strips `<think>` tags from the result.
- `from_rc_config` builds the `LLMConfig`: base URL from config or `PROVIDER_PRESETS`, retries from config, and the MetaClaw bridge may swap in a proxy URL. `rate_limit_enabled=False` is hardcoded there, so the rate limiter is off in a pipeline run. Anthropic and kimi-anthropic get an `AnthropicAdapter` on the ORIGINAL URL, not the proxy.
- With `models.by_stage` on (OpenRouter only), `chat` without `model=` picks the model and reasoning effort for the current stage (`_routed_task`, `berb/llm/registry.py`, `STAGE_TASKS`); a call with an image goes to the vision model.
- Wire format is `chat_completions` or `responses`, chosen by `wire_api`.
- `LLMResponse` carries the provider-reported `cost` and `cached_tokens`.
- Across providers: a fallback provider reads its key from the environment variable named after it with `_API_KEY`, must have a preset base URL, and gets its models from `fallback_provider_models`. An explicit `model=` is sent to every provider in turn.
- ACP runs do not go through here. `berb/llm/acp_client.py`, `ACPClient` records no cost, so they are absent from `cost_report.json`.

## Connected to

- **owns:** retry and backoff, circuit breaker state, request encoding per wire format.
- **joins:** [[cost-tracker]] (records), [[vision]] (gate and encoders), [[llm-factory]] (builds and wraps it), `berb/llm/registry.py`, `model_pins_temperature`, `berb/llm/anthropic_adapter.py`, `berb/llm/prompt_cache.py`.
- **looks-like-but-is-not:** `berb/llm/output_limits.py`, `Stage` is its OWN enum, separate from the pipeline's. `chat(stage=...)` bridges them by integer value only, so renumbering either silently changes token caps. The cap applies only when `max_tokens` is None, and the pipeline's call path always passes `max_tokens` (`berb/pipeline/_prompt_helpers.py`, `_chat_with_prompt`), so it is bypassed there.

## If you change this

- **Hits:** every LLM call. A change to the `chat` signature also hits the wrappers ([[smart-client-router]], [[model-cascade]]) and `_chat_with_prompt`.
- **Hits:** code that builds an `LLMClient` directly and so bypasses the factory: `berb/pipeline/stage_impls/_literature.py`, `_execute_knowledge_extract` (a fast model for stage 6, only on OpenRouter); `berb/pipeline/stage_impls/_export.py`, `adversarial_client` (cross-model check); `berb/pipeline/metaclaw_post.py`; `berb/hyperagent/meta_agent.py` (its package is parked); and `create_client_from_yaml` in this file.
- **Hits:** tests `tests/test_berb_llm.py`, `tests/test_llm_prompt_caching.py`, `tests/test_smart_client_seam.py`, `tests/test_output_limits.py`, `tests/test_minimax_provider.py`, `tests/test_critical_components.py` (breaker and rate limiter).
- **Does not hit:** model choice policy, which is `berb/llm/registry.py` and [[smart-client-router]].
- **Watch:** when every model fails the caller sees a `RuntimeError` saying so; the real reason is in `__cause__`, as `preflight` shows.

## Surfaces

| Surface | Role |
|---|---|
| `execute_stage` through the factory | builds it and passes it to every stage |
| `berb run` preflight | calls `preflight`, which every client and wrapper defines |

## See

- Source: `berb/llm/client.py`
