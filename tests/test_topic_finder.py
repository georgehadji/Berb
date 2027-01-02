"""Tests for berb.trends.topic_finder."""

from __future__ import annotations

import json

import pytest

from berb.literature.models import Paper
from berb.trends.topic_finder import find_topics, free_topics

ARNOLD = Paper(
    paper_id="a",
    title="Arclength as a chaos indicator",
    abstract="We test two systems. Whether the indicator detects Arnold diffusion remains open.",
    year=2024,
)
SLOW = Paper(
    paper_id="b",
    title="Diffusion in coupled maps",
    abstract="Here diffusion is slower than any power law in the perturbation.",
    year=2023,
)
FAST = Paper(
    paper_id="c",
    title="Power-law diffusion in coupled maps",
    abstract="In the same map diffusion follows a power law in the perturbation.",
    year=2024,
)
OPEN_QUOTE = "Whether the indicator detects Arnold diffusion remains open."


def gap(quotes, kind="open_question"):
    return {"kind": kind, "gap": "Arnold diffusion is untested", "quotes": quotes}


def topic(**changes):
    return {
        "title": "Arclength and Arnold diffusion",
        "question": "Does the indicator detect it?",
        "observable": "Arclength of the orbit after n steps",
        "predictions": [
            {
                "claim": "It misses slow diffusion.",
                "refuted_if": "It finds half of the cases.",
                "basis": "a guess",
            }
        ],
        "method": "Two coupled standard maps",
        "hours": 6,
        "if_confirmed": "The indicator has a limit.",
        "if_refuted": "A cheap test exists.",
        "gaps": [1],
        **changes,
    }


def run(gaps, topics, papers=(ARNOLD,), **options):
    return find_topics(
        ["symplectic maps"],
        search=lambda _field: list(papers),
        read=lambda _prompt: json.dumps({"gaps": gaps}),
        propose=lambda _prompt: json.dumps({"topics": topics}),
        **{"free": False, **options},
    )


def test_topic_carries_the_sentence_it_rests_on():
    report = run([gap({"1": OPEN_QUOTE})], [topic()])

    assert report.topics[0].gaps[0].quotes == ((ARNOLD, OPEN_QUOTE),)
    assert OPEN_QUOTE in report.to_markdown()
    assert "Not checked for novelty" in report.to_markdown()
    source = report.to_dict()["topics"][0]["gaps"][0]["sources"][0]
    assert source["paper"]["title"] == ARNOLD.title


def test_invented_sentence_gives_no_gap_and_no_second_call():
    def propose(_prompt):
        raise AssertionError("no gap to propose topics from")

    report = find_topics(
        ["maps"],
        search=lambda _field: [ARNOLD],
        read=lambda _prompt: json.dumps({"gaps": [gap({"1": "Nobody has studied this at all."})]}),
        propose=propose,
        free=False,
    )
    assert report.gaps == report.topics == ()
    assert "No topic found" in report.to_markdown()


def test_contradiction_needs_a_sentence_from_each_paper():
    slow = "diffusion is slower than any power law in the perturbation"
    fast = "diffusion follows a power law in the perturbation"
    papers = (FAST, SLOW)

    assert not run([gap({"2": slow}, "contradiction")], [topic()], papers).topics
    assert run([gap({"1": fast, "2": slow}, "contradiction")], [topic()], papers).topics


@pytest.mark.parametrize(
    "changes",
    [
        {"gaps": [7]},
        {"gaps": []},
        {"gaps": None},
        {"observable": ""},
        {"predictions": []},
        {"predictions": "It misses slow diffusion."},
        {"predictions": [{"claim": "It misses slow diffusion.", "basis": "a guess"}]},
        {"if_refuted": None},
        {"hours": 25},
        {"hours": 0},
        {"hours": "a day"},
        {"hours": float("nan")},
    ],
)
def test_unusable_topic_is_dropped(changes):
    assert run([gap({"1": OPEN_QUOTE})], [topic(**changes)]).topics == ()


def test_each_part_of_a_prediction_shows_its_own_refutation_and_basis():
    parts = [
        {"claim": "Larger steps work.", "refuted_if": "They fail.", "basis": "Derived from order."},
        {"claim": "The gain ends at e = 0.6.", "refuted_if": "It does not end."},
    ]
    report = run([gap({"1": OPEN_QUOTE})], [topic(predictions=parts)])

    text = report.to_markdown()
    for shown in ("They fail.", "It does not end.", "Derived from order.", "none given"):
        assert shown in text
    assert report.to_dict()["topics"][0]["predictions"][1]["refuted_if"] == "It does not end."


def test_count_limits_the_topics():
    assert len(run([gap({"1": OPEN_QUOTE})], [topic()] * 5, count=2).topics) == 2


def test_own_topics_take_turns_and_fill_the_empty_places():
    own = [topic(title=f"Own {n}", gaps=[1]) for n in range(3)]

    def propose(prompt):
        return json.dumps({"topics": [topic()] if OPEN_QUOTE in prompt else own})

    report = find_topics(
        ["maps"],
        search=lambda _field: [ARNOLD],
        read=lambda _prompt: json.dumps({"gaps": [gap({"1": OPEN_QUOTE})]}),
        propose=propose,
        count=3,
    )
    assert [t.title for t in report.topics] == ["Own 0", topic()["title"], "Own 1"]
    # The model saw no gap, so a gap number in its reply means nothing.
    assert [len(t.gaps) for t in report.topics] == [0, 1, 0]
    assert "no published sentence states this gap" in report.to_markdown()


def test_own_topics_do_not_need_the_literature_but_keep_the_other_rules():
    def search(_field):
        raise RuntimeError("down")

    reply = json.dumps({"topics": [topic(hours=25), topic()]})
    report = find_topics(["maps"], search=search, read=lambda _p: "{}", propose=lambda _p: reply)
    assert len(report.topics) == 1
    assert len(free_topics(["maps"], lambda _p: reply)) == 1


def test_cutoff_removes_later_and_undated_papers():
    later = Paper(paper_id="l", title="Later", abstract="x" * 50, year=2025)
    undated = Paper(paper_id="u", title="Undated", abstract="y" * 50)
    seen = []

    find_topics(
        ["maps"],
        search=lambda _field: [later, undated, ARNOLD],
        read=lambda prompt: seen.append(prompt) or "{}",
        propose=lambda _prompt: "{}",
        year_max=2024,
    )
    assert ARNOLD.title in seen[0]
    assert "Later" not in seen[0]
    assert "Undated" not in seen[0]


def test_one_failed_search_keeps_the_other_fields():
    def search(field):
        if field == "broken":
            raise RuntimeError("down")
        return [ARNOLD]

    report = find_topics(
        ["broken", "maps"], search=search, read=lambda _p: "{}", propose=lambda _p: "{}"
    )
    assert report.papers_read == 1


def test_papers_are_read_in_batches_with_their_own_numbers():
    papers = [
        Paper(
            paper_id=str(n),
            title=f"Study {chr(65 + n)} of {'resonance' * (n + 1)}",
            abstract=f"The case number {n} of this family remains an open problem.",
            year=2024,
        )
        for n in range(21)
    ]

    def read(prompt):
        last = papers[20]
        if last.abstract not in prompt:
            return "{}"
        return json.dumps({"gaps": [gap({"1": last.abstract})]})

    report = find_topics(
        ["maps"],
        search=lambda _f: papers,
        read=read,
        propose=lambda _p: json.dumps({"topics": [topic()]}),
        free=False,
    )
    assert report.topics[0].gaps[0].quotes[0][0] is papers[20]


def test_command_writes_the_report(monkeypatch, tmp_path, capsys):
    from types import SimpleNamespace

    from berb import cli

    replies = iter(
        [
            {"gaps": [gap({"1": OPEN_QUOTE})]},
            {"topics": [topic()]},
            {"topics": [topic(title="Own")]},
        ]
    )
    tasks = []

    def chat(_messages, task, **_options):
        tasks.append(task)
        return SimpleNamespace(content=json.dumps(next(replies)))

    client = SimpleNamespace(chat=chat)
    asked = {}

    def search(_field, **options):
        asked.update(options)
        return [ARNOLD]

    monkeypatch.setattr("berb.llm.create_llm_client", lambda _config: client)
    monkeypatch.setattr("berb.literature.search.search_papers", search)
    config = SimpleNamespace(
        research=SimpleNamespace(domains=("maps",)),
        trends=SimpleNamespace(sources=()),
        llm=SimpleNamespace(s2_api_key="", provider="openai"),
    )
    monkeypatch.setattr(cli.RCConfig, "load", lambda *_a, **_k: config)
    (tmp_path / "c.yaml").touch()

    code = cli.main(
        ["trends", "--suggest-topics", "-c", str(tmp_path / "c.yaml")]
        + ["--no-check", "--until-year", "2024", "-o", str(tmp_path / "out")]
    )

    assert code == 0
    assert asked["year_max"] == 2024
    # Without the task a reasoning model gets no room to think, and its answer is empty.
    assert tasks == ["literature", "reasoning", "reasoning"]
    assert json.loads((tmp_path / "out/topics.json").read_text("utf-8"))["topics"]
    printed = capsys.readouterr().out
    assert "Arclength and Arnold diffusion" in printed
    assert "## 1. Own" in printed
