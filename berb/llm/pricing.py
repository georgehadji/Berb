"""List prices for LLM calls, read from the model catalogue.

The catalogue (``openrouter_models_data.py``) is the only price table in Berb.
A YAML file can override single prices for a caller with its own rates:

    version: "2027-01"
    models:
      openai/gpt-4o-mini: {input: 0.15, output: 0.60}   # USD per 1M tokens

Usage:
    table = PricingTable()
    cost = table.compute_cost("openai/gpt-4o-mini", prompt_tokens=500, completion_tokens=200)
"""

from __future__ import annotations

import logging
from pathlib import Path

from berb.llm.catalogue import find_model

logger = logging.getLogger(__name__)


class PricingTable:
    """Model prices: overrides from a file first, then the catalogue."""

    def __init__(self, pricing_path: Path | str | None = None) -> None:
        """Initialize pricing table.

        Args:
            pricing_path: Optional YAML file with prices that replace the
                catalogue's.
        """
        self.version = "catalogue"
        self._overrides: dict[str, tuple[float, float]] = {}
        if pricing_path is not None:
            self._load_yaml(Path(pricing_path))

    def _load_yaml(self, path: Path) -> None:
        """Load price overrides from a YAML file."""
        if not path.exists():
            logger.warning("Pricing file %s not found, using catalogue prices", path)
            return

        try:
            import yaml

            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                logger.warning("Invalid pricing file: expected a mapping, got %s", type(data))
                return

            self.version = str(data.get("version", self.version))
            for model_id, prices in (data.get("models") or {}).items():
                if isinstance(prices, dict):
                    self._overrides[model_id] = (
                        float(prices.get("input", 0.0)),
                        float(prices.get("output", 0.0)),
                    )
                elif isinstance(prices, list) and len(prices) >= 2:
                    self._overrides[model_id] = (float(prices[0]), float(prices[1]))
        except Exception as e:
            logger.warning("Failed to load pricing file %s: %s", path, e)

    def get_price(self, model: str) -> tuple[float, float] | None:
        """Get (input, output) price in USD per 1M tokens, or None if unknown."""
        if model in self._overrides:
            return self._overrides[model]
        entry = find_model(model)
        if model.endswith(":free") and (entry is None or entry.id != model):
            return (0.0, 0.0)
        return None if entry is None else (entry.input_price, entry.output_price)

    def compute_cost(
        self,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
    ) -> float | None:
        """Cost in USD of one call, or None if the model is unknown."""
        prices = self.get_price(model)
        if prices is None:
            return None
        return (prompt_tokens * prices[0] + completion_tokens * prices[1]) / 1_000_000
