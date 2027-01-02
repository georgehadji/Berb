"""Reading JSON from a model without trusting it."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from berb.integrity.anchors import quote_in_text
from berb.llm.cost_tracker import SpendingLimitReachedError
from berb.utils.model_json import ask_json, read_entries, read_number, read_strings


def _raising(error: Exception):
    def ask(_prompt: str) -> str:
        raise error

    return ask


def test_a_failed_call_or_a_reply_without_an_object_is_empty() -> None:
    assert ask_json(lambda _: '```json\n{"a": 1}\n```', "?") == {"a": 1}
    assert ask_json(lambda _: "[1]", "?") == {}
    assert ask_json(_raising(RuntimeError("outage")), "?") == {}


def test_the_spending_limit_is_not_an_empty_answer() -> None:
    with pytest.raises(SpendingLimitReachedError):
        ask_json(_raising(SpendingLimitReachedError("spent")), "?")


def test_readers_ignore_what_has_the_wrong_shape() -> None:
    assert read_entries({"x": [{"a": 1}, "b"]}, "x") == [{"a": 1}]
    assert read_entries({"x": "b"}, "x") == []
    assert read_strings([" a ", "", 3]) == ("a",)
    assert read_strings("a") == ()
    assert [read_number(v, 3) for v in ("2", 3, 4, 0, "x")] == [2, 3, 0, 0, 0]


def test_a_quote_must_occur_and_be_long_enough() -> None:
    text = "The median crossing  time grows\nwith the strength."
    assert quote_in_text("“median crossing time grows with”", text)
    assert not quote_in_text("median", text)
    assert not quote_in_text("the median crossing time falls", text)


def test_stage_8_stops_at_the_spending_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from berb.literature import novelty
    from berb.pipeline.stage_impls._synthesis import _check_novelty

    def refused(*_args, **_kwargs):
        raise SpendingLimitReachedError("spent")

    config = MagicMock()
    config.perplexity.enabled = False
    monkeypatch.setattr(novelty, "check_novelty", refused)
    with pytest.raises(SpendingLimitReachedError):
        _check_novelty(tmp_path, tmp_path, config, None, "## Hypothesis 1\nx")
