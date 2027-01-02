"""Lenient JSON parsing for LLM replies."""

from __future__ import annotations

import json
import re
from typing import Any

_FENCE_OPEN = re.compile(r"^```(?:json)?\s*\n?")
_FENCE_CLOSE = re.compile(r"\n?```\s*$")


def parse_llm_json(text: str | None, default: Any) -> Any:
    """Parse JSON from an LLM reply, tolerating a surrounding markdown code fence.

    Returns *default* for empty input, a JSON ``null``, or anything unparsable.
    """
    stripped = (text or "").strip()
    if stripped.startswith("```"):
        stripped = _FENCE_CLOSE.sub("", _FENCE_OPEN.sub("", stripped))
    if stripped in ("", "null"):
        return default
    try:
        return json.loads(stripped)
    except (json.JSONDecodeError, ValueError, TypeError):
        return default


def parse_json_object(text: str) -> dict[str, Any] | None:
    """The reply's JSON object, fenced or not, or ``None`` for anything else."""
    result = parse_llm_json(text, None)
    return result if isinstance(result, dict) else None
