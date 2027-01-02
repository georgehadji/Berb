"""Tests for scripts/trial_base_model_topics.py: it spends money and has to stay blind."""

from __future__ import annotations

import importlib
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from berb.literature.models import Paper

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
trial = importlib.import_module("trial_base_model_topics")
backtest = importlib.import_module("backtest_topics")

PAPERS = [
    Paper(paper_id=str(n), title=f"{w} in the standard map", abstract="Orbits stick. " * 40)
    for n, w in enumerate(
        "Noise Flux Drift Traps Islands Webs Tori Gaps Waves Kicks Loops Shear".split()
    )
]
GOOD = " A new barrier\nYear: 2027\nAbstract: " + "We measure how orbits cross it. " * 12


@pytest.fixture
def paid(monkeypatch):
    """Both models, at $0.01 a draft and $0.10 a chat, without a network."""
    state = SimpleNamespace(spent=0.0, prompts=[], drafts=0, text=GOOD, reason="stop")

    def urlopen(request, timeout):
        state.drafts += 1
        state.body = json.loads(request.data)
        state.url = request.full_url
        choice = {"text": state.text, "finish_reason": state.reason}
        reply = {"choices": [choice], "usage": {"cost": 0.01, "prompt_tokens": 9}}
        return io.BytesIO(json.dumps(reply).encode())

    def chat(messages, **_options):
        state.spent += 0.1
        prompt = messages[0]["content"]
        state.prompts.append(prompt)
        keys = ("title", "question", "observable", "method", "if_confirmed", "if_refuted")
        topic = {k: f"{k} text" for k in keys} | {"hours": 2}
        topic["predictions"] = [{"claim": "c", "refuted_if": "r", "basis": "b"}]
        named = [topic | {"drafts": [1]}, topic | {"drafts": [999]}]
        return SimpleNamespace(
            content=json.dumps({"topics": named if "invented" in prompt else [topic]})
        )

    def record(_model, _tokens_in, _tokens_out, *, reported_cost):
        state.spent += reported_cost

    tracker = SimpleNamespace(total_usd=lambda: state.spent, record_from_llm_response=record)
    llm = SimpleNamespace(s2_api_key="", base_url="https://x/api/v1", get_api_key=lambda: "k")
    config = SimpleNamespace(llm=llm)
    monkeypatch.setattr(trial.RCConfig, "load", lambda *_a, **_k: config)
    monkeypatch.setattr(trial.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(trial, "search_papers", lambda _q, **_k: PAPERS)
    monkeypatch.setattr(trial, "get_cost_tracker", lambda: tracker)
    monkeypatch.setattr(backtest, "get_cost_tracker", lambda: tracker)
    monkeypatch.setattr(backtest, "routes_by_stage", lambda _config: False)
    monkeypatch.setattr(backtest, "create_llm_client", lambda _c: SimpleNamespace(chat=chat))
    report = SimpleNamespace(verdicts=(), to_dict=dict)
    monkeypatch.setattr(trial, "check", lambda *_a, **_k: report)
    return state


def run(out: Path, limit: str = "3", drafts: str = "10") -> int:
    return trial.main(["-c", "x", "-o", str(out), "--max-cost", limit, "--drafts", drafts])


def test_rater_cannot_see_the_source(paid, tmp_path):
    assert run(tmp_path) == 0

    assert sorted(json.loads((tmp_path / "key.json").read_text("utf-8"))) == ["drafts", "own"]
    blind = (tmp_path / "blind.md").read_text("utf-8").lower()
    assert "draft" not in blind
    assert "a new barrier" not in blind
    assert paid.url.endswith("/api/v1/completions")
    assert paid.body["prompt"].endswith("Title:")
    assert len(json.loads((tmp_path / "novelty.json").read_text("utf-8"))) == 2


def test_second_run_pays_nothing(paid, tmp_path):
    run(tmp_path)
    before = (paid.drafts, paid.spent)
    run(tmp_path)
    assert (paid.drafts, paid.spent) == before


def test_stops_before_the_limit(paid, tmp_path):
    with pytest.raises(SystemExit, match="limit"):
        run(tmp_path, limit="0.6", drafts="500")
    assert paid.spent <= 0.6


def test_stops_when_every_request_fails(paid, tmp_path, monkeypatch):
    def fail(*_a, **_k):
        raise OSError("no route")

    monkeypatch.setattr(trial.urllib.request, "urlopen", fail)
    with pytest.raises(SystemExit, match="every request"):
        run(tmp_path)


def test_cut_off_drafts_are_not_used(paid, tmp_path):
    paid.reason = "length"
    with pytest.raises(SystemExit, match="No usable draft"):
        run(tmp_path)


@pytest.mark.parametrize(
    "text",
    [
        "A title with no abstract",
        "A title\nAbstract: too short",
        "Noise in the standard map\nAbstract: " + "words " * 100,
    ],
)
def test_bad_drafts_are_dropped(text):
    assert trial.read_draft(text, [p.title for p in PAPERS]) is None
