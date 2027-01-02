"""Lookup in the model catalogue, the one place that holds facts about a model.

Prices, context lengths and capability flags live in
``openrouter_models_data.OPENROUTER_MODELS`` and nowhere else. Code that needs
one of them asks ``find_model`` instead of keeping a table of its own.
"""

from __future__ import annotations

from berb.llm.openrouter_models_data import OPENROUTER_MODELS, OpenRouterModel


def _lookup_keys(model: str) -> tuple[str, ...]:
    """Candidate catalogue keys for `model`: as given, then variant-stripped."""
    if ":" in model:
        return (model, model.rsplit(":", 1)[0])
    return (model,)


def _bare_name(model: str) -> str:
    """Drop the vendor prefix and any ``:variant`` suffix."""
    name = model.rsplit(":", 1)[0] if ":" in model else model
    return name.rsplit("/", 1)[-1]


def find_model(model: str) -> OpenRouterModel | None:
    """The catalogue row for *model*, or ``None`` when it is not catalogued.

    The catalogue is keyed by OpenRouter ids (``anthropic/claude-sonnet-4.6``).
    A ``:variant`` suffix is ignored, and a bare name (``claude-sonnet-4.6``),
    which is how a vendor's own API calls the model, is matched too.
    """
    for key in _lookup_keys(model):
        if key in OPENROUTER_MODELS:
            return OPENROUTER_MODELS[key]
    bare = _bare_name(model)
    return next((row for row in OPENROUTER_MODELS.values() if _bare_name(row.id) == bare), None)
