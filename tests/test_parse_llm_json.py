"""parse_llm_json: fence-tolerant JSON parsing for LLM replies (PaperOrchestra PR1)."""

from __future__ import annotations

import pytest

from berb.pipeline._helpers import parse_llm_json


@pytest.mark.parametrize(
    "text",
    [
        '{"a": 1}',
        '```json\n{"a": 1}\n```',
        '```\n{"a": 1}\n```',
        '  ```json\n{"a": 1}```  ',
    ],
)
def test_parses_plain_and_fenced(text: str) -> None:
    assert parse_llm_json(text, None) == {"a": 1}


@pytest.mark.parametrize("text", ["", "not json", "```json\n{broken\n```"])
def test_returns_default_on_failure(text: str) -> None:
    assert parse_llm_json(text, "dflt") == "dflt"


def test_ensemble_wrapper_delegates() -> None:
    from berb.review.ensemble import _safe_json_loads

    assert _safe_json_loads("```json\n[1]\n```", None) == [1]
