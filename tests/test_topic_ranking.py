"""Tests for berb.trends.topic_ranking."""

from __future__ import annotations

import json
import urllib.parse
from types import SimpleNamespace

import pytest

from berb.literature.models import Paper
from berb.trends.topic_finder import Gap, Prediction, Topic
from berb.trends.topic_ranking import DYNAMICS_JOURNALS, Journal, rank_topics

CMDA = DYNAMICS_JOURNALS[0]
CRITERIA = ["the indicator detects slow diffusion", "a symplectic map in four dimensions"]
SOURCE = Paper(paper_id="s", title="Arclength indicator", abstract="Diffusion is open.", year=2024)
PART = Prediction("It does not.", "It does.", "a guess")


def topic(title="Diffusion and arclength"):
    gap = Gap("open_question", "untested", ((SOURCE, "Diffusion is open."),))
    return Topic(title, "Does it?", "Median time", (PART,), "Maps", 6, "a", "b", (gap,))


def related(count, venue=CMDA.name, year=2024, start=0):
    words = ("torus", "web", "chain", "layer", "island", "net")
    return [
        Paper(
            paper_id=f"{venue}{n}",
            title=f"Transport through the {words[n]} of {venue} {year}",
            abstract=f"We study a {words[n]}.",
            venue=venue,
            year=year,
        )
        for n in range(start, start + count)
    ]


def judge(*, quotes=None, scores=(4, 4, 4), related_numbers=range(1, 61)):
    """A model that answers each of the three prompts."""

    def ask(prompt):
        if "single most important claim" in prompt:
            claim = {"hypothesis": 1, "claim": "c", "criteria": CRITERIA, "queries": ["diffusion"]}
            return json.dumps({"claims": [claim]})
        if "strict referee" in prompt:
            names = ("significance", "clarity", "robustness")
            value = scores(prompt) if callable(scores) else scores
            return json.dumps(
                {n: {"score": s, "reason": "r"} for n, s in zip(names, value, strict=True)}
                | {"risks": ["may take too long"], "related": list(related_numbers)}
            )
        papers = [{"paper": 1, "quotes": quotes}] if quotes else []
        closest = [{"paper": 1, "differs": "d"}]
        return json.dumps(
            {"papers": papers, "matches": papers, "overlaps": papers, "closest": closest}
        )

    return ask


OTHER = Paper(paper_id="o", title="Unrelated", abstract="Nothing similar here.", year=2023)


def run(topics=None, *, ask=None, found=(OTHER,), journal_papers=None, **options):
    options.setdefault("journals", DYNAMICS_JOURNALS)
    papers = related(3) if journal_papers is None else journal_papers
    return rank_topics(
        topics or [topic()],
        ask=ask or judge(),
        search=lambda _queries: list(found),
        search_journals=lambda _query, issns: list(papers),
        **options,
    )


def test_topic_with_novelty_and_fit_passes_with_its_evidence():
    report = run()

    item = report.ranked[0]
    assert item.total == 12
    assert [(j.name, len(p)) for j, p in item.journals] == [(CMDA.name, 3)]
    text = report.to_markdown()
    assert "may take too long" in text
    assert "Transport through the torus" in text
    assert report.to_dict()["topics"][0]["journals"][0]["name"] == CMDA.name


def test_two_related_papers_are_too_few_for_a_fit_but_keep_the_topic():
    report = run(journal_papers=related(2))
    assert not report.ranked[0].journals
    assert "No target journal published 3 related papers" in report.to_markdown()
    assert report.to_dict()["topics"][0]["poor_journal_fit"] is True


def test_topic_that_fits_a_journal_comes_before_a_better_score_without_one():
    model = judge()

    def ask(prompt):
        if "strict referee" in prompt and "Homeless" in prompt:
            return judge(scores=(5, 5, 5), related_numbers=[])(prompt)
        return model(prompt)

    report = run([topic("Homeless"), topic("Fitting")], ask=ask)
    assert [t.topic.title for t in report.ranked] == ["Fitting", "Homeless"]


def test_only_papers_the_model_calls_related_count():
    assert run(ask=judge(related_numbers=[1, 2, 99])).ranked[0].poor_fit


def test_venue_names_match_without_punctuation():
    report = run(journal_papers=related(3, "Chaos Solitons and Fractals"))
    assert report.ranked[0].journals[0][0].name == "Chaos, Solitons & Fractals"


def test_unknown_novelty_does_not_pass():
    report = run(ask=lambda _prompt: "no json")
    assert report.rejected[0].rejected == "its novelty could not be checked"


def test_covered_topic_does_not_pass(monkeypatch):
    from berb.literature.novelty import Claim, NoveltyReport, NoveltyVerdict, Overlap

    full = NoveltyReport("t", (NoveltyVerdict(Claim("c"), Overlap.FULL),))
    monkeypatch.setattr("berb.trends.topic_ranking.check_novelty", lambda *_a, **_k: full)
    assert run().rejected[0].rejected == "published work already covers it"


def test_incomplete_scores_do_not_pass():
    report = run(ask=judge(scores=(4, 9, 4)))
    assert "no usable assessment" in report.rejected[0].rejected


def test_empty_assessment_is_asked_again():
    model, asked = judge(), []

    def ask(prompt):
        if "strict referee" in prompt:
            asked.append(prompt)
            if len(asked) == 1:
                return ""
        return model(prompt)

    assert run(ask=ask).ranked
    assert len(asked) == 2


def test_failed_journal_search_is_not_a_poor_fit():
    def down(_query, issns):
        raise RuntimeError("OpenAlex request failed")

    report = rank_topics(
        [topic()],
        ask=judge(),
        search=lambda _q: [OTHER],
        search_journals=down,
        journals=DYNAMICS_JOURNALS,
    )
    assert report.rejected[0].rejected == "the journal search failed"


def test_best_scores_come_first_and_the_rest_are_listed():
    def scores(prompt):
        return (5, 5, 5) if "Strong" in prompt else (2, 2, 2)

    report = run([topic("Weak"), topic("Strong")], ask=judge(scores=scores), top=1)
    assert [t.topic.title for t in report.ranked] == ["Strong"]
    assert report.rejected[0].rejected == "ranked below the best 1"


def test_cutoff_leaves_out_later_and_undated_papers():
    late = [*related(2), *related(2, year=2025, start=2), *related(1, year=0, start=4)]
    assert run(journal_papers=late, year_max=2024).ranked[0].poor_fit
    assert not run(journal_papers=late).ranked[0].poor_fit


def test_field_without_journals_skips_the_fit_check():
    report = run(journals=(), journal_papers=())
    assert not report.ranked[0].poor_fit
    assert "journal fit was not checked" in report.to_markdown()


@pytest.mark.parametrize("journal", DYNAMICS_JOURNALS, ids=lambda j: j.issn)
def test_issn_check_digit(journal: Journal):
    digits = [10 if c == "X" else int(c) for c in journal.issn.replace("-", "")]
    assert sum(d * w for d, w in zip(digits, range(8, 0, -1), strict=True)) % 11 == 0


def test_openalex_filters_by_journal_and_years(monkeypatch):
    from berb.literature import openalex_client

    seen = []
    monkeypatch.setattr(
        openalex_client, "_request_with_retry", lambda url, _email: seen.append(url) or {}
    )
    openalex_client.search_openalex(
        "maps", year_min=2022, year_max=2024, issns=["0923-2958", "0019-1035"]
    )
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(seen[0]).query)
    assert query["filter"][0].split(",") == [
        "from_publication_date:2022-01-01",
        "to_publication_date:2024-12-31",
        "primary_location.source.issn:0923-2958|0019-1035",
    ]


def test_command_checks_topics_up_to_the_cutoff(monkeypatch):
    from berb import cli

    calls = {}
    monkeypatch.setattr(
        "berb.llm.rerank.try_rerank", lambda config, *_a: calls.update(rerank=config)
    )

    def search(_queries, **options):
        calls["all"] = options
        return [OTHER]

    def search_journals(_query, **options):
        calls["journals"] = options
        return related(3)

    monkeypatch.setattr("berb.literature.search.search_papers_multi_query", search)
    monkeypatch.setattr("berb.literature.openalex_client.search_openalex", search_journals)
    config = SimpleNamespace(
        perplexity=SimpleNamespace(enabled=True, api_key_env="NO_SUCH_KEY"),
        llm=SimpleNamespace(s2_api_key="", base_url=""),
    )
    report = cli._check_topics(
        config,
        [topic("Arnold diffusion in symplectic maps")],
        judge(),
        2022,
        2024,
        5,
        "client config",
    )

    assert report.ranked
    assert calls["all"]["year_max"] == calls["journals"]["year_max"] == 2024
    assert calls["all"]["perplexity_top_up"] is False
    assert calls["rerank"] == "client config"
    assert calls["journals"]["issns"] == [j.issn for j in DYNAMICS_JOURNALS]
