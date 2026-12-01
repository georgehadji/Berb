"""parse_llm_json: fence-tolerant JSON parsing for LLM replies (PaperOrchestra PR1)."""

from __future__ import annotations

import pytest

from berb.utils.json_parse import parse_llm_json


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


def test_pipeline_helpers_reexports_the_same_function() -> None:
    from berb.pipeline import _helpers

    assert _helpers.parse_llm_json is parse_llm_json
