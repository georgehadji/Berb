"""Tests for berb.trends — Research Trend Tracker (Agent D1).

25+ tests covering feeds, trend_analyzer,
daily_digest and literature/trends.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import patch

from berb.literature.trends import LiteratureTrendAnalyzer
from berb.trends.daily_digest import DailyDigest
from berb.trends.feeds import FeedManager
from berb.trends.trend_analyzer import _STOPWORDS, TrendAnalyzer

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_papers(n: int = 10) -> list[dict[str, Any]]:
    """Generate synthetic papers for testing."""
    papers = []
    for i in range(n):
        papers.append(
            {
                "title": f"Transformer attention mechanism for graph neural networks part {i}",
                "authors": (
                    [
                        {"name": "Alice Smith"},
                        {"name": "Bob Jones"},
                    ]
                    if i % 2 == 0
                    else ["Alice Smith", "Charlie Brown"]
                ),
                "abstract": (
                    "We propose a transformer-based attention approach for "
                    "graph neural networks using contrastive learning on ImageNet "
                    "and CIFAR datasets. Our diffusion model achieves SOTA results."
                ),
                "url": f"https://arxiv.org/abs/2026.{i:05d}",
                "source": "arxiv" if i % 2 == 0 else "semantic_scholar",
                "published_date": "2026-03-01",
            }
        )
    return papers


# ===================================================================
# FeedManager tests
# ===================================================================


class TestFeedManager:
    def test_init_filters_supported_sources(self):
        fm = FeedManager(sources=("arxiv", "invalid_source", "semantic_scholar"))
        assert fm.sources == ("arxiv", "semantic_scholar")

    def test_supported_sources(self):
        assert "arxiv" in FeedManager.SUPPORTED_SOURCES
        assert "semantic_scholar" in FeedManager.SUPPORTED_SOURCES
        assert "openalex" in FeedManager.SUPPORTED_SOURCES

    def test_fetch_deduplicates_by_title(self):
        fm = FeedManager(sources=("arxiv",))
        # Mock _fetch_arxiv to return duplicates
        papers = [
            {"title": "Same Title", "source": "arxiv"},
            {"title": "Same Title", "source": "arxiv"},
            {"title": "Different Title", "source": "arxiv"},
        ]
        with patch.object(fm, "_fetch_arxiv", return_value=papers):
            result = fm.fetch_recent_papers(["ml"], max_papers=10)
        assert len(result) == 2

    def test_fetch_respects_max_papers(self):
        fm = FeedManager(sources=("arxiv",))
        papers = [{"title": f"Paper {i}", "source": "arxiv"} for i in range(20)]
        with patch.object(fm, "_fetch_arxiv", return_value=papers):
            result = fm.fetch_recent_papers(["ml"], max_papers=5)
        assert len(result) == 5

    def test_fetch_handles_source_failure(self):
        fm = FeedManager(sources=("arxiv",))
        with patch.object(fm, "_fetch_arxiv", side_effect=RuntimeError("fail")):
            result = fm.fetch_recent_papers(["ml"])
        assert result == []

    def test_fetch_empty_title_excluded(self):
        fm = FeedManager(sources=("arxiv",))
        papers = [
            {"title": "", "source": "arxiv"},
            {"title": "  ", "source": "arxiv"},
            {"title": "Valid Paper", "source": "arxiv"},
        ]
        with patch.object(fm, "_fetch_arxiv", return_value=papers):
            result = fm.fetch_recent_papers(["ml"])
        assert len(result) == 1


# ===================================================================
# TrendAnalyzer tests
# ===================================================================


class TestTrendAnalyzer:
    def test_analyze_empty(self):
        analyzer = TrendAnalyzer()
        result = analyzer.analyze([])
        assert result["paper_count"] == 0
        assert result["rising_keywords"] == []

    def test_analyze_extracts_keywords(self):
        analyzer = TrendAnalyzer()
        papers = _make_papers(10)
        result = analyzer.analyze(papers)
        assert result["paper_count"] == 10
        assert len(result["rising_keywords"]) > 0

    def test_keywords_exclude_stopwords(self):
        analyzer = TrendAnalyzer()
        papers = _make_papers(10)
        result = analyzer.analyze(papers)
        for kw in result["rising_keywords"]:
            for word in kw["keyword"].split():
                assert word not in _STOPWORDS

    def test_extract_authors_dict_format(self):
        analyzer = TrendAnalyzer()
        papers = [{"authors": [{"name": "Alice"}, {"name": "Bob"}]} for _ in range(5)]
        authors = analyzer._extract_authors(papers)
        assert any(a["author"] == "Alice" for a in authors)

    def test_extract_authors_string_format(self):
        analyzer = TrendAnalyzer()
        papers = [{"authors": ["Alice", "Bob"]} for _ in range(5)]
        authors = analyzer._extract_authors(papers)
        assert any(a["author"] == "Alice" for a in authors)

    def test_extract_datasets(self):
        analyzer = TrendAnalyzer()
        papers = [
            {"title": "Training on ImageNet and CIFAR", "abstract": ""},
            {"title": "MNIST results", "abstract": "evaluated on GLUE benchmark"},
        ]
        datasets = analyzer._extract_datasets(papers)
        ds_names = {d["dataset"] for d in datasets}
        assert "ImageNet" in ds_names
        assert "CIFAR" in ds_names

    def test_extract_methods(self):
        analyzer = TrendAnalyzer()
        papers = [
            {"title": "Transformer attention", "abstract": "using diffusion models"},
            {"title": "GAN for images", "abstract": "contrastive learning approach"},
        ]
        methods = analyzer._extract_methods(papers)
        method_names = {m["method"] for m in methods}
        assert "transformer" in method_names or "attention" in method_names

    def test_tokenize(self):
        tokens = TrendAnalyzer._tokenize("Hello World! It's a test-case.")
        assert "hello" in tokens
        assert "world" in tokens
        assert "it's" in tokens
        assert "test-case" in tokens

    def test_source_distribution(self):
        papers = [
            {"source": "arxiv"},
            {"source": "arxiv"},
            {"source": "semantic_scholar"},
        ]
        dist = TrendAnalyzer._source_distribution(papers)
        assert dist["arxiv"] == 2
        assert dist["semantic_scholar"] == 1

    def test_generate_trend_report(self):
        analyzer = TrendAnalyzer()
        analysis = analyzer.analyze(_make_papers(10))
        report = analyzer.generate_trend_report(analysis)
        assert "Research Trend Analysis" in report
        assert "10 papers" in report

    def test_min_keyword_length(self):
        analyzer = TrendAnalyzer(min_keyword_length=5)
        papers = [{"title": "AI is a big deal", "abstract": ""}] * 5
        keywords = analyzer._extract_keywords(papers)
        # Short words like "deal" (4 chars) should be excluded by min_keyword_length=5
        # but "big" is only 3 chars so excluded too
        for kw in keywords:
            for word in kw["keyword"].split():
                assert len(word) >= 5 or word in _STOPWORDS


# ===================================================================
# DailyDigest tests
# ===================================================================


class TestDailyDigest:
    def test_generate_basic_no_papers(self):
        fm = FeedManager(sources=())
        digest = DailyDigest(fm)
        result = asyncio.run(digest.generate(["ml"]))
        assert "No new papers found" in result

    def test_generate_basic_with_papers(self):
        fm = FeedManager(sources=("arxiv",))
        papers = _make_papers(3)
        with patch.object(fm, "fetch_recent_papers", return_value=papers):
            digest = DailyDigest(fm)
            result = asyncio.run(digest.generate(["ml"]))
        assert "Daily Paper Digest" in result
        assert "Papers found: 3" in result

    def test_generate_basic_truncates_abstract(self):
        fm = FeedManager(sources=("arxiv",))
        papers = [{"title": "Test", "abstract": "x" * 500, "authors": [], "url": ""}]
        with patch.object(fm, "fetch_recent_papers", return_value=papers):
            digest = DailyDigest(fm)
            result = asyncio.run(digest.generate(["ml"]))
        assert "..." in result

    def test_parse_summary_valid(self):
        response = "SUMMARY: Great paper on attention | RELEVANCE: 4"
        summary, relevance = DailyDigest._parse_summary(response)
        assert summary == "Great paper on attention"
        assert relevance == 4

    def test_parse_summary_no_format(self):
        response = "Just a plain text response."
        summary, relevance = DailyDigest._parse_summary(response)
        assert summary == response
        assert relevance == 3  # default

    def test_parse_summary_clamped(self):
        response = "SUMMARY: x | RELEVANCE: 99"
        _, relevance = DailyDigest._parse_summary(response)
        assert relevance == 5

    def test_generate_and_save(self, tmp_path: Path):
        fm = FeedManager(sources=("arxiv",))
        papers = _make_papers(2)
        with patch.object(fm, "fetch_recent_papers", return_value=papers):
            digest = DailyDigest(fm)
            result_path = asyncio.run(digest.generate_and_save(tmp_path, ["ml"]))
        assert result_path.exists()
        assert result_path.read_text(encoding="utf-8").startswith("## Daily Paper Digest")

    def test_author_formatting_dict(self):
        fm = FeedManager(sources=("arxiv",))
        papers = [
            {
                "title": "T",
                "abstract": "",
                "url": "",
                "authors": [{"name": "A"}, {"name": "B"}, {"name": "C"}, {"name": "D"}],
            }
        ]
        with patch.object(fm, "fetch_recent_papers", return_value=papers):
            digest = DailyDigest(fm)
            result = asyncio.run(digest.generate(["ml"]))
        assert "et al." in result


# ===================================================================
# LiteratureTrendAnalyzer tests
# ===================================================================


class TestLiteratureTrendAnalyzer:
    def test_no_client_returns_empty(self):
        lta = LiteratureTrendAnalyzer()
        assert lta.get_daily_papers(["ml"]) == []

    def test_analyze_keyword_trends_no_client(self):
        lta = LiteratureTrendAnalyzer()
        result = lta.analyze_keyword_trends(["ml"])
        assert result["total_papers"] == 0

    def test_find_emerging_topics_no_client(self):
        lta = LiteratureTrendAnalyzer()
        assert lta.find_emerging_topics(["ml"]) == []

    def test_find_emerging_topics_filters_bigrams(self):
        """Only bigrams with count >= 3 are considered emerging."""
        lta = LiteratureTrendAnalyzer(search_client="fake")
        papers = _make_papers(20)
        with patch.object(lta, "get_daily_papers", return_value=papers):
            topics = lta.find_emerging_topics(["ml"])
        for t in topics:
            assert t["type"] == "bigram"
            assert t["frequency"] >= 3
