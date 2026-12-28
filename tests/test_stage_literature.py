"""Stage 5: the screening prompt must fit a model's context."""

from __future__ import annotations

import json
from types import SimpleNamespace

from berb.pipeline.stage_impls import _literature as lit


def test_long_author_lists_are_shortened_without_changing_the_row() -> None:
    row = {"title": "Joint search", "authors": [{"name": f"A{i}"} for i in range(3000)]}
    sent = json.loads(lit._screening_candidates([row]))
    assert [a["name"] for a in sent["authors"]] == ["A0", "A1", "A2"]
    assert len(row["authors"]) == 3000


def test_prompt_is_cut_at_the_limit_keeping_the_first_rows(monkeypatch) -> None:
    rows = [{"title": f"P{i}", "abstract": "x" * 80, "authors": "A, B"} for i in range(50)]
    monkeypatch.setattr(lit, "_SCREEN_PROMPT_CHARS", 1000)
    text = lit._screening_candidates(rows)
    titles = [json.loads(line)["title"] for line in text.splitlines()]
    assert len(text) <= 1000 and titles == [f"P{i}" for i in range(len(titles))]
    assert 1 < len(titles) < 50


def test_scores_are_joined_to_the_original_record() -> None:
    rows = [
        {"cite_key": "li2020a", "title": "First", "doi": "10/1", "abstract": "one"},
        {"cite_key": "li2020a", "title": "Second", "doi": "10/2", "abstract": "two"},
    ]
    screened = [
        {"cite_key": "li2020a", "title": "second", "relevance_score": 0.9},  # key is shared
        {"cite_key": "li2020a", "title": "Reworded", "relevance_score": 0.8},
        "not a dict",
    ]
    out = lit._join_candidates(screened, rows)
    assert [(r["doi"], r["relevance_score"]) for r in out] == [("10/2", 0.9), ("10/1", 0.8)]


def test_candidates_are_reranked_on_openrouter_and_kept_when_it_fails(monkeypatch):
    rows = [{"title": "a"}, {"title": "b"}, {"title": "c"}]
    llm = SimpleNamespace(config=SimpleNamespace(base_url="https://openrouter.ai/api/v1"))
    monkeypatch.setattr("berb.llm.rerank.rerank", lambda *_: [2, 0, 1])
    assert [r["title"] for r in lit._rerank_candidates(llm, "t", rows)] == ["c", "a", "b"]

    def down(*_):
        raise OSError("down")

    monkeypatch.setattr("berb.llm.rerank.rerank", down)
    assert lit._rerank_candidates(llm, "t", rows) == rows
    assert lit._rerank_candidates(None, "t", rows) == rows
