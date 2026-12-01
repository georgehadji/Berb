"""Targeted citation resolution (PaperOrchestra PR6): berb/literature/targeted.py + stage 16."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from berb.adapters import AdapterBundle
from berb.config import RCConfig
from berb.literature.models import Author, Paper
from berb.literature.targeted import (
    ResolvedHint,
    merge_bibtex,
    merge_candidates,
    resolve_hints,
)
from berb.llm.client import LLMResponse
from berb.pipeline.stage_impls import _paper_writing as pw
from berb.writing.paper_plan import CitationHint, PaperPlan

CIFAR_TITLE = "Learning Multiple Layers of Features from Tiny Images"
CIFAR = Paper("p1", CIFAR_TITLE, (Author("Alex Krizhevsky"),), 2009, source="openalex")
RESNET_TITLE = "Deep Residual Learning for Image Recognition"
RESNET = Paper("p2", RESNET_TITLE, (Author("Kaiming He"),), 2016)


def _hint(name: str, year: int | None = None) -> CitationHint:
    return CitationHint(kind="dataset", name=name, year_hint=year)


def _resolve(
    hints: Sequence[CitationHint],
    titles: Sequence[str | None],
    found: Mapping[str, Sequence[Paper]],
    **kw: Any,
) -> tuple[tuple[ResolvedHint, ...], list[str]]:
    searched: list[str] = []

    def search(title: str) -> Sequence[Paper]:
        searched.append(title)
        return found.get(title, [])

    return resolve_hints(hints, propose_titles=lambda b: titles, search=search, **kw), searched


def test_resolves_exact_title_within_a_year() -> None:
    (r,), _ = _resolve([_hint("CIFAR-10", 2010)], [CIFAR_TITLE], {CIFAR_TITLE: [RESNET, CIFAR]})
    assert r.outcome == "resolved" and r.paper is CIFAR
    assert r.cite_key == "krizhevsky2009multiple" and r.similarity == 1.0


def test_rejects_low_similarity_and_year_mismatch() -> None:
    (low,), _ = _resolve([_hint("CIFAR")], ["Tiny Images"], {"Tiny Images": [CIFAR]})
    assert low.outcome == "low_similarity" and low.paper is None
    (old,), _ = _resolve([_hint("CIFAR", 2011)], [CIFAR_TITLE], {CIFAR_TITLE: [CIFAR]})
    assert old.outcome == "year_mismatch" and old.cite_key is None


def test_missing_titles_are_misses_never_errors() -> None:
    results, searched = _resolve([_hint("A"), _hint("B")], [None, "  "], {})
    assert [r.outcome for r in results] == ["no_title", "no_title"] and searched == []

    def boom(batch: Sequence[CitationHint]) -> list[str | None]:
        raise RuntimeError("llm down")

    failed = resolve_hints([_hint("A")], propose_titles=boom, search=lambda t: [CIFAR])
    assert [r.outcome for r in failed] == ["no_title"]
    short, _ = _resolve([_hint("A"), _hint("B")], [CIFAR_TITLE], {CIFAR_TITLE: [CIFAR]})
    assert [r.outcome for r in short] == ["no_title", "no_title"]  # length mismatch


def test_search_error_does_not_stop_the_rest() -> None:
    def search(title: str) -> Sequence[Paper]:
        if title == "bad":
            raise TimeoutError("api")
        return [CIFAR] if title == CIFAR_TITLE else []

    results = resolve_hints(
        [_hint("X"), _hint("Y"), _hint("CIFAR")],
        propose_titles=lambda b: ["bad", "nothing", CIFAR_TITLE],
        search=search,
    )
    assert [r.outcome for r in results] == ["search_error", "no_match", "resolved"]


def test_duplicates_and_key_conflicts() -> None:
    hints = [_hint("CIFAR"), _hint("cifar"), _hint("CIFAR-10"), _hint("ResNet")]
    existing = {"deep residual learning for image recognition": "he2016deep"}
    results, searched = _resolve(
        hints,
        [CIFAR_TITLE, CIFAR_TITLE, RESNET_TITLE],  # "cifar" collapsed into "CIFAR"
        {CIFAR_TITLE: [CIFAR], RESNET_TITLE: [RESNET]},
        existing=existing,
    )
    assert len(results) == 3 and len(searched) == 3
    assert [(r.outcome, r.cite_key) for r in results] == [
        ("resolved", "krizhevsky2009multiple"),
        ("duplicate", "krizhevsky2009multiple"),  # same paper twice in one batch
        ("duplicate", "he2016deep"),  # already in the bibliography
    ]
    (clash,), _ = _resolve(
        [_hint("CIFAR")],
        [CIFAR_TITLE],
        {CIFAR_TITLE: [CIFAR]},
        existing={"some other paper": "krizhevsky2009multiple"},
    )
    assert clash.outcome == "key_conflict" and clash.cite_key is None


def test_max_hints_caps_the_lookups() -> None:
    seen: list[int] = []

    def propose(batch: Sequence[CitationHint]) -> list[str | None]:
        seen.append(len(batch))
        return [None] * len(batch)

    results = resolve_hints(
        [_hint("A"), _hint("B"), _hint("C")],
        propose_titles=propose,
        search=lambda t: [],
        max_hints=2,
    )
    assert seen == [2] and [r.outcome for r in results] == ["no_title", "no_title", "capped"]


def test_merges_are_byte_stable_without_papers_and_append_otherwise() -> None:
    rows = '{"title": "Old", "cite_key": "old2020"}\n'
    bib = "@article{old2020,\n  title={Old},\n}\n"
    assert merge_candidates(rows, []) is rows and merge_bibtex(bib, []) is bib
    merged = merge_candidates(rows, [CIFAR]).splitlines()
    assert merged[0] == rows.strip()
    assert json.loads(merged[1])["source"] == "targeted"
    assert json.loads(merged[1])["cite_key"] == "krizhevsky2009multiple"
    merged_bib = merge_bibtex(bib, [CIFAR])
    assert merged_bib.startswith(bib.rstrip()) and "@" in merged_bib[len(bib) :]
    assert "krizhevsky2009multiple" in merged_bib and merged_bib.endswith("}\n")
    assert merge_candidates("", [CIFAR]).count("\n") == 1


# --- stage 16 -----------------------------------------------------------------

PLAN = {
    "sections": [
        {
            "heading": "Experiments",
            "citation_hints": [
                {"kind": "dataset", "name": "CIFAR-10", "year_hint": 2009},
                {"kind": "baseline", "name": "ResNet"},
                {"kind": "metric", "name": "Made-up score"},
            ],
        }
    ]
}


class _LLM:
    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResponse:
        self.calls.append({"user": messages[-1]["content"], **kwargs})
        return LLMResponse(content=self.replies.pop(0), model="fake")


def _config(tmp_path: Path, enabled: bool = True) -> RCConfig:
    data = {
        "project": {"name": "rc-test", "mode": "docs-first"},
        "research": {"topic": "t", "domains": ["ml"]},
        "runtime": {"timezone": "UTC"},
        "notifications": {"channel": "local"},
        "llm": {
            "provider": "openai-compatible",
            "base_url": "http://localhost:1234/v1",
            "api_key_env": "RC_TEST_KEY",
            "primary_model": "fake-model",
        },
        "experiment": {"mode": "sandbox"},
        "knowledge_base": {"backend": "markdown", "root": str(tmp_path / "kb")},
        "writing": {
            "outline": {"structured": True},
            "targeted_citations": {"enabled": enabled},
        },
    }
    return RCConfig.from_dict(data, project_root=tmp_path, check_paths=False, check_security=False)


ROW = json.dumps({"title": RESNET_TITLE, "cite_key": "he2016deep"}) + "\n"
BIB = "@article{he2016deep,\n  title={Deep Residual Learning for Image Recognition},\n}\n"


def _run(tmp_path: Path) -> tuple[Path, Path]:
    run = tmp_path / "run"
    (run / "stage-04").mkdir(parents=True)
    (run / "stage-04" / "candidates.jsonl").write_text(ROW, encoding="utf-8")
    (run / "stage-04" / "references.bib").write_text(BIB, encoding="utf-8")
    (run / "stage-22").mkdir()  # a later stage from an earlier full run: never merged into
    (run / "stage-22" / "references.bib").write_text("@misc{stale22,}\n", encoding="utf-8")
    (run / "stage-16").mkdir()
    return run, run / "stage-16"


def _stage16(run: Path, stage: Path, cfg: RCConfig, llm: _LLM) -> Any:
    return pw._execute_paper_outline(stage, run, cfg, AdapterBundle(), llm=llm)  # type: ignore[arg-type]


def test_stage16_merges_resolved_hints_and_keys_the_outline(tmp_path: Path, monkeypatch) -> None:
    searched: list[dict[str, Any]] = []

    def fake_search(title: str, **kw: Any) -> list[Paper]:
        searched.append({"title": title, **kw})
        return {CIFAR_TITLE: [CIFAR], RESNET_TITLE: [RESNET]}.get(title, [])

    monkeypatch.setattr(pw, "search_papers", fake_search)
    run, stage = _run(tmp_path)
    titles = {"titles": [CIFAR_TITLE, RESNET_TITLE, None]}
    llm = _LLM(json.dumps(PLAN), "```json\n" + json.dumps(titles) + "\n```")  # fenced reply
    result = _stage16(run, stage, _config(tmp_path), llm)

    assert {"candidates.jsonl", "references.bib", "targeted_citations.json"} <= set(
        result.artifacts
    )
    assert llm.calls[1]["temperature"] == 0.0 and llm.calls[1]["json_mode"] is True
    assert llm.calls[1]["strip_thinking"] is True
    assert '"name": "CIFAR-10"' in llm.calls[1]["user"]
    assert all(s["limit"] == 3 and "arxiv" not in s["sources"] for s in searched)

    rows = (stage / "candidates.jsonl").read_text(encoding="utf-8")
    assert rows.startswith(ROW) and rows.count("\n") == 2 and '"source": "targeted"' in rows
    bib = (stage / "references.bib").read_text(encoding="utf-8")
    assert bib.startswith(BIB.rstrip()) and "krizhevsky2009multiple" in bib
    assert "stale22" not in bib

    outline = (stage / "outline.md").read_text(encoding="utf-8")
    assert "Cite [krizhevsky2009multiple] if it is listed" in outline
    assert "Cite [he2016deep] if it is listed" in outline  # existing entry, existing key
    assert "Cite if listed in AVAILABLE REFERENCES (metric): Made-up score" in outline
    plan = PaperPlan.model_validate_json((stage / "outline.json").read_text(encoding="utf-8"))
    assert plan.sections[0].citation_hints[0].cite_key == "krizhevsky2009multiple"
    log = json.loads((stage / "targeted_citations.json").read_text(encoding="utf-8"))
    assert [r["outcome"] for r in log] == ["resolved", "duplicate", "no_title"]

    # Stage 17: planned keys the draft left out become one stage-19 directive.
    assert pw._targeted_keys(run, None) == ["krizhevsky2009multiple", "he2016deep"]
    assert pw._targeted_keys(run, {"he2016deep"}) == ["he2016deep"]
    (directive,) = pw._targeted_directives(run, "As shown [he2016deep].", None)
    assert "available in the bibliography" in directive
    assert "[krizhevsky2009multiple]" in directive and "he2016deep" not in directive
    assert pw._targeted_directives(run, "[krizhevsky2009multiple] [he2016deep]", None) == []
    (capped,) = pw._targeted_directives(run, "", None, top_n=1)
    assert "[krizhevsky2009multiple]" in capped and "he2016deep" not in capped


def test_stage16_retries_an_empty_title_reply(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(pw, "search_papers", lambda title, **kw: [CIFAR])
    run, stage = _run(tmp_path)
    titles = json.dumps({"titles": [CIFAR_TITLE, None, None]})
    llm = _LLM(json.dumps(PLAN), "", titles)
    _stage16(run, stage, _config(tmp_path), llm)
    assert llm.calls[2]["max_tokens"] == 2 * llm.calls[1]["max_tokens"]
    log = json.loads((stage / "targeted_citations.json").read_text(encoding="utf-8"))
    assert log[0]["outcome"] == "resolved"


def test_stage16_failed_merge_write_leaves_no_partial_set(tmp_path: Path, monkeypatch) -> None:
    from berb.literature import targeted

    def boom(existing_bib: str, papers: Sequence[Paper]) -> str:
        raise OSError("locked")

    monkeypatch.setattr(pw, "search_papers", lambda title, **kw: [CIFAR])
    monkeypatch.setattr(targeted, "merge_bibtex", boom)
    run, stage = _run(tmp_path)
    llm = _LLM(json.dumps(PLAN), json.dumps({"titles": [CIFAR_TITLE, None, None]}))
    result = _stage16(run, stage, _config(tmp_path), llm)
    assert result.artifacts[0] == "outline.md" and "references.bib" not in result.artifacts
    assert not (stage / "candidates.jsonl").exists() and not (stage / "references.bib").exists()
    # The outline names no key that never reached a bibliography.
    assert "krizhevsky2009multiple" not in (stage / "outline.md").read_text(encoding="utf-8")
    assert "krizhevsky2009multiple" not in (stage / "outline.json").read_text(encoding="utf-8")
    # The lookup log survives for audit; the unmerged hit carries no key.
    assert "targeted_citations.json" in result.artifacts
    log = json.loads((stage / "targeted_citations.json").read_text(encoding="utf-8"))
    assert log[0]["outcome"] == "resolved" and log[0]["cite_key"] is None


def test_stage16_failed_lookup_still_writes_the_outline(tmp_path: Path, monkeypatch) -> None:
    def boom(*args: object, **kwargs: object) -> tuple[()]:
        raise RuntimeError("lookup down")

    monkeypatch.setattr(pw, "_resolve_citation_hints", boom)
    run, stage = _run(tmp_path)
    result = _stage16(run, stage, _config(tmp_path), _LLM(json.dumps(PLAN)))
    assert result.artifacts[0] == "outline.md"
    assert "targeted_citations.json" not in result.artifacts
    assert not (stage / "targeted_citations.json").exists()


def test_stage4_rerun_drops_the_stage16_merge(tmp_path: Path) -> None:
    from berb.pipeline._io_helpers import _drop_targeted_merge

    run, stage = _run(tmp_path)
    for name in ("candidates.jsonl", "references.bib", "targeted_citations.json", "outline.md"):
        (stage / name).write_text("x", encoding="utf-8")
    _drop_targeted_merge(run)
    assert [p.name for p in stage.iterdir()] == ["outline.md"]
    _drop_targeted_merge(tmp_path / "no-such-run")  # nothing to drop: no error


def test_stage16_rerun_without_hits_removes_the_stale_merge(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(pw, "search_papers", lambda title, **kw: [])
    run, stage = _run(tmp_path)
    for name in ("candidates.jsonl", "references.bib"):
        (stage / name).write_text("stale merge", encoding="utf-8")
    llm = _LLM(json.dumps(PLAN), json.dumps({"titles": [CIFAR_TITLE, None, None]}))
    result = _stage16(run, stage, _config(tmp_path), llm)
    assert "references.bib" not in result.artifacts
    assert not (stage / "candidates.jsonl").exists() and not (stage / "references.bib").exists()
    log = json.loads((stage / "targeted_citations.json").read_text(encoding="utf-8"))
    assert log[0]["outcome"] == "no_match"


def test_stage16_disabled_makes_no_lookup(tmp_path: Path, monkeypatch) -> None:
    def no_search(title: str, **kw: Any) -> list[Paper]:
        raise AssertionError("searched with the flag off")

    monkeypatch.setattr(pw, "search_papers", no_search)
    run, stage = _run(tmp_path)
    plan = json.loads(json.dumps(PLAN))
    plan["sections"][0]["citation_hints"][0]["cite_key"] = "invented2020key"  # LLM's own key
    llm = _LLM(json.dumps(plan))
    result = _stage16(run, stage, _config(tmp_path, enabled=False), llm)
    assert len(llm.calls) == 1 and "targeted_citations.json" not in result.artifacts
    assert not (stage / "references.bib").exists()
    outline = (stage / "outline.md").read_text(encoding="utf-8")
    assert "Cite if listed" in outline and "invented2020key" not in outline
