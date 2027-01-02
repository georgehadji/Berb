"""Let a base model continue a text, through OpenRouter's completions endpoint.

A base model follows no instructions, so it cannot take a chat request.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from berb.llm.rerank import post

if TYPE_CHECKING:
    from collections.abc import Sequence

    from berb.llm.client import LLMConfig


def complete(
    config: LLMConfig, model: str, prompt: str, *, max_tokens: int, stop: Sequence[str], seed: int
) -> str | None:
    """What *model* writes after *prompt*, or None if it ran out of tokens before an end.

    Only OpenRouter is supported; the caller checks ``config.base_url``. Raises on any
    network or API error, and when the spending limit is reached.
    """
    from berb.llm.client import _usage_cost
    from berb.llm.cost_tracker import current_attribution, get_cost_tracker

    tracker = get_cost_tracker()
    with tracker.reserve(tracker.most_usd(model, len(prompt), max_tokens)):
        data = post(
            config,
            "completions",
            {
                "model": model,
                "prompt": prompt,
                "max_tokens": max_tokens,
                "temperature": 1.0,
                "stop": list(stop),
                "seed": seed,
                "usage": {"include": True},
            },
        )
        usage = data.get("usage") or {}
        stage, phase = current_attribution()
        tracker.record_from_llm_response(
            model,
            int(usage.get("prompt_tokens") or 0),
            int(usage.get("completion_tokens") or 0),
            stage=stage,
            phase=phase,
            reported_cost=_usage_cost(usage),
        )
    choice = data["choices"][0]
    return None if choice.get("finish_reason") == "length" else str(choice.get("text") or "")
