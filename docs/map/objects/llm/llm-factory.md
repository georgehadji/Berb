---
type: object
cluster: llm
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/llm/__init__.py
---

# create_llm_client (the factory and its wrapper stack)

Picks the base client and optionally wraps it (`berb/llm/__init__.py`, `create_llm_client`). It is what makes the config flags `llm.provider`, `llm.fallback_providers`, `nadirclaw`, `token_tracking` and `cascade` take effect.

## Why this shape

Each feature is a wrapper with the same `chat` and `config` seam, so the order is the behaviour:

```
base:    acp -> ACPClient | fallback_providers -> MultiProviderLLMClient | else LLMClient
wrap 1:  SmartLLMClient      if nadirclaw.enabled OR token_tracking.enabled
wrap 2:  CascadingLLMClient  if cascade.enabled AND cascade.steps non-empty
```

The cascade sits outside the smart client, so each rung's explicit `model=` bypasses NadirClaw routing (see [[model-cascade]]).

## Shape

- Imports are lazy, and re-exports are resolved on first access, so light importers do not pull in httpx.
- `PROVIDER_PRESETS` holds base URLs for ten providers: openai, openrouter, deepseek, xai, perplexity, anthropic, kimi-anthropic, novita, minimax, openai-compatible.
- Callers: `berb/pipeline/executor.py`, `execute_stage` (every stage); `berb/cli.py`, `cmd_run` (preflight) and `cmd_eval` (paper-quality judge); `berb/pipeline/experiment_repair.py`.
- Code that builds `LLMClient` directly gets no failover, routing, cascade or token tracking. [[llm-client]] lists those places.
- The executor keeps a client only if it has `base_url` and `api_key`, except ACP; otherwise stages get `llm=None`.

## Connected to

- **owns:** the wrap order, and which config flag enables which layer.
- **joins:** [[llm-client]], [[smart-client-router]], [[model-cascade]], `ACPClient`, and the `llm`, `nadirclaw`, `token_tracking` and `cascade` sections of `berb/config.py`.
- **looks-like-but-is-not:** the public API. `create_llm_client`, `LLMClient` and `SmartLLMClient` are NOT in `__all__`; see [public API](public-api.md).

## If you change this

- **Hits:** every stage's LLM behaviour; the config sections above; `tests/test_smart_client_seam.py`, `tests/test_model_cascade.py`.
- **Hits:** adding a wrapper: it must expose `chat`, `config` AND `preflight`. The executor reads `config.base_url` and `config.api_key`, `berb/pipeline/_prompt_helpers.py`, `_chat_with_prompt` changes `llm.config.timeout_sec` for one call, and `cmd_run` calls `preflight` on the factory's result.
- **Hits:** adding a provider to `PROVIDER_PRESETS`: `tests/test_provider_presets.py` pins the exact set, and the `berb init` wizard has its own separate tables (`berb/cli.py`, `_PROVIDER_URLS`, with `_PROVIDER_CHOICES` and `_PROVIDER_MODELS`). `berb/llm/cross_model.py` also reads the presets.
- **Does not hit:** the direct constructors; update them separately if the change must reach them.

Checked against the working tree, which had uncommitted edits to `berb/cli.py`.

## Surfaces

| Surface | Role |
|---|---|
| `berb run` stages | indirect, through the executor |
| `berb run` start | direct, for the preflight check |
| `berb eval` | direct, for the judge model |

## See

- Source: `berb/llm/__init__.py`
