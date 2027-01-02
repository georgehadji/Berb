"""Tests for topics from abstracts that a base model invents."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace

import pytest

from berb.literature.models import Paper
from berb.llm.client import LLMClient, LLMConfig
from berb.llm.cost_tracker import CostTracker
from berb.llm.registry import DRAFT_MODEL
from berb.trends.topic_drafts import Draft, _read, write_drafts
from berb.trends.topic_finder import analogous_topics, draft_topics, find_topics

PAPERS = [
    Paper(paper_id=str(n), title=f"{w} in the standard map", abstract="Orbits stick. " * 40)
    for n, w in enumerate("Noise Flux Drift Traps Islands Webs Tori Gaps".split())
]
CONFIG = LLMConfig(base_url="https://openrouter.ai/api/v1", api_key="k")
BODY = "\nYear: 2027\nAbstract: " + "We measure how orbits cross it. " * 12
ENTRY = {
    key: f"{key} text"
    for key in ("title", "question", "observable", "method", "if_confirmed", "if_refuted")
} | {"hours": 2, "predictions": [{"claim": "c", "refuted_if": "r", "basis": "b"}]}


@pytest.fixture
def service(monkeypatch):
    """OpenRouter at $0.001 a draft, without a network."""
    state = SimpleNamespace(sent=[], reason="stop", down=False, tracker=CostTracker())

    def urlopen(request, timeout):
        if state.down:
            raise OSError("no route")
        body = json.loads(request.data)
        state.url = request.full_url
        state.sent.append(body)
        choice = {"text": f" Barrier {body['seed']}{BODY}", "finish_reason": state.reason}
        usage = {"cost": 0.001, "prompt_tokens": 900, "completion_tokens": 300}
        return io.BytesIO(json.dumps({"choices": [choice], "usage": usage}).encode())

    monkeypatch.setattr("berb.llm.rerank.urllib.request.urlopen", urlopen)
    monkeypatch.setattr("berb.llm.cost_tracker.get_cost_tracker", lambda: state.tracker)
    return state


def test_drafts_continue_real_abstracts_and_their_cost_is_recorded(service):
    drafts = write_drafts(CONFIG, PAPERS, 10, year=2027)

    assert sorted(d.title for d in drafts) == sorted(f"Barrier {n}" for n in range(10))
    assert service.url.endswith("/api/v1/completions")
    body = service.sent[0]
    assert body["model"] == DRAFT_MODEL
    assert body["prompt"].endswith("Title:") and body["prompt"].count("Abstract:") == 6
    assert service.tracker.total_usd() == pytest.approx(0.01)


def test_cut_off_drafts_are_left_out(service):
    service.reason = "length"
    assert write_drafts(CONFIG, PAPERS, 3, year=2027) == []


def test_a_failed_service_ends_after_one_batch(service):
    service.down = True
    assert write_drafts(CONFIG, PAPERS, 100, year=2027) == []


def test_drafts_stop_before_the_limit_and_later_calls_still_go_through(service):
    service.tracker.set_limit(0.05)
    write_drafts(CONFIG, PAPERS, 500, year=2027)

    assert 0 < len(service.sent) < 500
    assert service.tracker.total_usd() <= 0.05
    with service.tracker.reserve(0.0001):
        pass


@pytest.mark.parametrize(
    "config", [None, LLMConfig(base_url="https://api.openai.com/v1", api_key="k")]
)
def test_other_services_are_not_asked(service, config):
    assert write_drafts(config, PAPERS, 5, year=2027) == []
    assert service.sent == []


@pytest.mark.parametrize(
    "text",
    [
        "A title with no abstract",
        "A title\nAbstract: too short",
        "Noise in the standard map\nAbstract: " + "words " * 100,
    ],
)
def test_incomplete_and_copied_drafts_are_dropped(text):
    assert _read(text, [p.title for p in PAPERS]) is None


def test_a_topic_must_name_a_draft_and_says_that_it_was_invented():
    entries = [ENTRY | {"drafts": [1, 1]}, ENTRY | {"drafts": [9]}, ENTRY]
    prompts = []

    def propose(prompt):
        prompts.append(prompt)
        return json.dumps({"topics": entries})

    (topic,) = draft_topics(["maps"], [Draft("Barrier", "x" * 300)], propose)

    assert topic.drafts == ("Barrier",)
    assert topic.to_dict()["drafts"] == ["Barrier"]
    assert "base model invented" in "\n".join(topic.to_lines())
    assert "no result, number or reference in them is a fact" in prompts[0]


@pytest.mark.parametrize("drafts", [[Draft("Barrier", "x" * 300)], []])
def test_the_sources_take_turns_and_work_without_drafts(drafts):
    def propose(prompt):
        invented = "invented" in prompt
        entry = ENTRY | {"title": "drafted" if invented else "own", "drafts": [1]}
        return json.dumps({"topics": [entry, entry]})

    report = find_topics(
        ["maps"],
        search=lambda _field: PAPERS,
        read=lambda _prompt: '{"gaps": []}',
        propose=propose,
        draft=lambda _papers: drafts,
    )

    expected = ["own", "drafted"] * 2 if drafts else ["own", "own"]
    assert [t.title for t in report.topics] == expected


def test_a_base_model_gets_no_chat_request(monkeypatch):
    client = LLMClient(CONFIG)
    monkeypatch.setattr(client, "_call_with_retry", lambda *_a, **_k: pytest.fail("sent"))

    with pytest.raises(Exception, match="base model"):
        client.chat([{"role": "user", "content": "q"}], model=DRAFT_MODEL)


def test_the_command_passes_the_number_of_drafts(monkeypatch, tmp_path):
    from berb import cli

    asked = []
    monkeypatch.setattr(
        "berb.trends.topic_drafts.write_drafts",
        lambda _config, _papers, count, **_: asked.append(count) or [],
    )
    monkeypatch.setattr("berb.literature.search.search_papers", lambda *_a, **_k: PAPERS)
    answer = SimpleNamespace(content='{"topics": [], "gaps": []}')
    monkeypatch.setattr(
        "berb.llm.create_llm_client", lambda _c: SimpleNamespace(chat=lambda *_a, **_k: answer)
    )
    config = SimpleNamespace(llm=SimpleNamespace(s2_api_key=""))
    monkeypatch.setattr("berb.llm.registry.routes_by_stage", lambda _c: False)
    args = {
        "until_year": 0,
        "count": 2,
        "max_hours": 24,
        "top": 2,
        "no_check": True,
        "output": None,
    }

    cli._suggest_topics(config, ["maps"], SimpleNamespace(**args, drafts=0, analogies=False))
    assert asked == []
    cli._suggest_topics(config, ["maps"], SimpleNamespace(**args, drafts=7, analogies=True))
    assert asked == [7]


ANALOGY = {
    "field": "ecology",
    "solved": "Two barriers in series add waiting times.",
    "mapping": "A patch is a resonance.",
    "breaks": "Orbits remember their past.",
}


def test_an_analogy_says_what_corresponds_to_what_and_comes_from_elsewhere():
    entries = [
        ENTRY | {"analogy": ANALOGY},
        ENTRY | {"analogy": ANALOGY | {"mapping": ""}},
        ENTRY | {"analogy": ANALOGY | {"field": "Maps"}},
        ENTRY,
    ]
    (topic,) = analogous_topics(["maps"], lambda _prompt: json.dumps({"topics": entries}))

    assert topic.to_dict()["analogy"] == ANALOGY
    text = "\n".join(topic.to_lines())
    assert "nothing checked" in text and "A patch is a resonance." in text


def test_analogies_are_asked_for_only_on_request():
    def propose(prompt):
        carried = "by analogy" in prompt
        entry = ENTRY | {"title": "carried" if carried else "own", "analogy": ANALOGY}
        return json.dumps({"topics": [entry]})

    def titles(**options):
        report = find_topics(
            ["maps"],
            search=lambda _field: PAPERS,
            read=lambda _prompt: '{"gaps": []}',
            propose=propose,
            **options,
        )
        return [t.title for t in report.topics]

    assert titles() == ["own"]
    assert titles(by_analogy=True) == ["own", "carried"]
