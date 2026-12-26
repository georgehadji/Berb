---
type: object
cluster: llm
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/llm/__init__.py
---

# berb.llm public API (`__all__`)

The supported import surface of `berb/llm/__init__.py`, decided 2026-09-02 (root `CLAUDE.md`). Its modules are treated as entry points by `scripts/check_reachability.py`, `PUBLIC_API_PACKAGES`, so published but internally unused code is not reported dead. `tests/test_public_api_contract.py` guards it.

## Why this shape

`__all__` is a published contract, not a list of what the pipeline uses. It is mostly presets, OpenRouter adapter names and vision helpers.

## Shape

- In `__all__`: `LLMProvider`, `get_provider_from_model`, `validate_model_for_provider`, `PROVIDER_PRESETS`, the vision names, the OpenRouter adapter names and the preset names.
- NOT in `__all__`: `LLMClient`, `MultiProviderLLMClient`, `SmartLLMClient`, `create_llm_client`. They work as imports but are outside the declared contract.
- Exports resolve on first access through `berb/_lazy.py`, `lazy_exports`. `PROVIDER_PRESETS` is the exception: it is defined inline.
- Adding a package to `PUBLIC_API_PACKAGES` is a product decision, not a way to quieten the dead-code gate.

## Connected to

- **joins:** [[vision]], [[llm-factory]], `berb/llm/presets.py`, `berb/llm/openrouter_adapter.py`, `.reachability-allowlist`.
- **looks-like-but-is-not:** the factory. Callers use `create_llm_client` heavily, but it is outside the contract.

## If you change this

- **Hits:** external importers of `berb.llm`; `tests/test_public_api_contract.py` (every exported name must resolve); the dead-code ratchet in CI.
- **Does not hit:** anything internal that imports `berb.llm.client` directly, which many modules do.

## Surfaces

| Surface | Role |
|---|---|
| external code importing `berb.llm` | consumers; none are recorded in this repo |
| `scripts/check_reachability.py` | treats the modules behind `__all__` as roots |

## See

- Source: `berb/llm/__init__.py`
- The other card with this name: [berb.literature public API](../literature/public-api.md)
