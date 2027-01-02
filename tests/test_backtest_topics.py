"""Tests for scripts/backtest_topics.py: it spends money, so its limit has to hold."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from berb.literature.models import Paper

_PATH = Path(__file__).parent.parent / "scripts" / "backtest_topics.py"
_SPEC = importlib.util.spec_from_file_location("backtest_topics", _PATH)
assert _SPEC and _SPEC.loader
backtest = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(backtest)

OPEN = "Whether the web is crossed in six dimensions remains open."
OLD = Paper(paper_id="o", title="Old work on maps", abstract=f"{OPEN} " * 10, year=2023)
NEW = Paper(paper_id="n", title="New work on maps", abstract="The web is crossed. " * 30, year=2025)


@pytest.fixture
def model(monkeypatch):
    """A model that costs $0.10 a call, with fixed literature."""
    state = SimpleNamespace(calls=0, years=[], reranked_with=set(), tasks=set())

    def chat(messages, task, **_options):
        state.calls += 1
        state.tasks.add(task)
        prompt = messages[0]["content"]
        topic = {
            k: f"{k} text"
            for k in ("title", "question", "observable", "method", "if_confirmed", "if_refuted")
        } | {"hours": 2, "gaps": [1]}
        topic["predictions"] = [{"claim": "c", "refuted_if": "r", "basis": "b"}]
        nearest = [{"paper": 1, "differs": "d"}]
        reply = {"topics": [topic], "papers": [], "closest": nearest}
        reply["gaps"] = [{"kind": "open_question", "gap": "g", "quotes": {"1": OPEN}}]
        if "single most important claim" in prompt:
            claim = {"hypothesis": 1, "claim": "c", "criteria": ["a", "b"], "queries": ["maps"]}
            reply = {"claims": [claim]}
        return SimpleNamespace(content=json.dumps(reply))

    def search_all(_queries, **options):
        state.years.append((options["year_min"], options["year_max"]))
        return [OLD, NEW]

    config = SimpleNamespace(llm=SimpleNamespace(s2_api_key="", base_url=""))
    monkeypatch.setattr(backtest.RCConfig, "load", lambda *_a, **_k: config)
    monkeypatch.setattr(backtest, "routes_by_stage", lambda _config: False)
    monkeypatch.setattr(
        backtest, "create_llm_client", lambda _c: SimpleNamespace(chat=chat, config="client")
    )
    monkeypatch.setattr(
        "berb.llm.rerank.try_rerank", lambda config, *_a: state.reranked_with.add(config)
    )
    monkeypatch.setattr(
        backtest, "get_cost_tracker", lambda: SimpleNamespace(total_usd=lambda: state.calls * 0.1)
    )
    monkeypatch.setattr(backtest, "search_papers_multi_query", search_all)
    monkeypatch.setattr(backtest, "search_papers", lambda _q, **_k: [OLD, NEW])
    monkeypatch.setattr(backtest, "search_openalex", lambda _q, **_k: [NEW])
    return state


def _args(out: Path, limit: str) -> list[str]:
    return ["-c", "x.yaml", "-o", str(out), "--max-cost", limit]


def test_writes_a_blind_list_and_a_separate_key(model, tmp_path, capsys):
    assert backtest.main(_args(tmp_path, "10")) == 0

    assert sorted(json.loads((tmp_path / "key.json").read_text("utf-8"))) == ["berb", "control"]
    blind = (tmp_path / "blind.md").read_text("utf-8")
    assert "berb" not in blind.lower()
    assert "control" not in blind.lower()
    rows = json.loads((tmp_path / "results.json").read_text("utf-8"))
    assert {r["until_cutoff"] for r in rows} == {"none"}
    assert set(model.years) == {(0, 0), (0, 2024), (2025, 0)}
    assert model.reranked_with == {"client"}
    # Without the task a reasoning model gets no room to think, and its answer is empty.
    assert model.tasks == {"literature", "reasoning", "review"}
    assert "1 topics" in capsys.readouterr().out


def test_stops_before_the_limit(model, tmp_path):
    with pytest.raises(SystemExit, match="the limit is"):
        backtest.main(_args(tmp_path, "0.75"))
    assert model.calls * 0.1 <= 0.75


def test_second_run_pays_for_nothing_it_already_has(model, tmp_path):
    backtest.main(_args(tmp_path, "10"))
    spent = json.loads((tmp_path / "cost.json").read_text("utf-8"))["usd"]
    model.calls = 0

    backtest.main(_args(tmp_path, "10"))
    assert model.calls == 0
    assert json.loads((tmp_path / "cost.json").read_text("utf-8"))["usd"] == pytest.approx(spent)


def test_second_run_keeps_the_topics_and_asks_again_after_a_broken_reply(model, tmp_path):
    backtest.main(_args(tmp_path, "10"))
    (tmp_path / "topics.json").unlink()  # as written by the first version of the script
    titles = [r["topic"]["title"] for r in json.loads((tmp_path / "results.json").read_text())]
    replies = json.loads((tmp_path / "replies.json").read_text("utf-8"))
    (tmp_path / "replies.json").write_text(json.dumps({**replies, list(replies)[-1]: ""}))
    model.calls = 0

    backtest.main(_args(tmp_path, "10"))
    assert model.calls == 1
    assert titles == [
        r["topic"]["title"] for r in json.loads((tmp_path / "results.json").read_text())
    ]
