---
type: object
cluster: llm
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/llm/vision.py
---

# Vision (image input)

Provider-neutral image parts: `berb/llm/vision.py`, `image_message` builds a multimodal message from text and file paths, and each client encodes it for its wire format. Only inline base64 images are supported.

## Why this shape

One neutral part list (`ImagePart`), so callers never know the wire format. The encoders are `to_openai_content` (chat completions, `image_url`), `to_responses_content` (Responses API, `input_image`) and `to_anthropic_content` (base64 `source`). A text-only message passes through unchanged, so encoding is safe to apply unconditionally.

## Shape

- `model_supports_vision` reads `supports_vision` from the catalogue `berb/llm/openrouter_models_data.py`, `OPENROUTER_MODELS`. It returns True, False, or None for a model not in the catalogue. It is the only reader of that flag in `berb/`.
- `ensure_vision_capable` raises `VisionUnsupportedError` only for a catalogued text-only model; an uncatalogued model is allowed through.
- The gate sits in `berb/llm/client.py`, `chat`, before the call.
- The live consumer is `berb/experiment/plot_verdict.py`, `VLMPlotCritic`. `berb/pipeline/stage_impls/_execution.py` selects it when `experiment.figure_agent` is enabled, `vision_model` is set and an LLM is present; otherwise it uses `PixelPlotCritic`.
- Remote image URLs are out of scope by design.

## Connected to

- **owns:** the neutral part format and the capability gate.
- **joins:** [[llm-client]], `berb/llm/anthropic_adapter.py`, and the catalogue, which is generated: refresh it with `scripts/refresh_openrouter_models.py --diff`, do not edit it by hand.
- **looks-like-but-is-not:** `berb/agents/figure_agent/` and `berb/literature/multimodal_search.py`, which do not use this path.

## If you change this

- **Hits:** `VLMPlotCritic`; `tests/test_llm_vision.py`, `tests/test_llm_vision_wiring.py`; the five names re-exported by `berb/llm/__init__.py`.
- **Hits:** adding a wire format needs a new encoder AND a client branch; `responses` uses its own path (`_messages_to_responses_input`).
- **Does not hit:** text-only calls.

Checked against the working tree, which had uncommitted edits to `berb/pipeline/stage_impls/_execution.py`.

## Surfaces

| Surface | Role |
|---|---|
| `VLMPlotCritic` | the only in-repo caller |
| public `berb.llm` API | `ImagePart`, `VisionUnsupportedError`, `encode_image`, `image_message`, `model_supports_vision` |

## See

- Source: `berb/llm/vision.py`
