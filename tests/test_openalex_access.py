"""OpenAlex: the free key, and what an outage means to a novelty check."""

from __future__ import annotations

import io
import json

import pytest

from berb.literature import openalex_client, search


def test_key_is_sent_in_a_header_only(monkeypatch):
    seen = []

    def urlopen(request, **_options):
        seen.append(request)
        return io.BytesIO(json.dumps({"results": []}).encode())

    monkeypatch.setattr(openalex_client.urllib.request, "urlopen", urlopen)
    monkeypatch.setenv("OPENALEX_API_KEY", "secret")
    openalex_client.search_openalex("maps")
    monkeypatch.delenv("OPENALEX_API_KEY")
    openalex_client.search_openalex("maps")

    assert [r.get_header("Authorization") for r in seen] == ["Bearer secret", None]
    assert "secret" not in seen[0].full_url


def test_required_source_that_fails_is_not_an_empty_result(monkeypatch):
    def fail(*_args, **_options):
        raise RuntimeError("429")

    monkeypatch.setattr(search, "search_openalex", fail)
    monkeypatch.setattr(search, "_cache_api", lambda: (lambda *_a: None, lambda *_a: None))
    options = {"sources": ("openalex",), "perplexity_top_up": False}
    assert search.search_papers_multi_query(["maps"], **options) == []
    with pytest.raises(RuntimeError, match="openalex"):
        search.search_papers_multi_query(["maps"], required_source="openalex", **options)
