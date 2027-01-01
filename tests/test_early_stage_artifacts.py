"""Stages 2-9 and 23: what one stage writes is what the next stages can use."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from berb.adapters import AdapterBundle
from berb.config import RCConfig
from berb.literature.models import Author, Paper
from berb.literature.verify import CitationResult, VerificationReport, VerifyStatus
from berb.pipeline import executor as rc_executor
from berb.pipeline.stages import StageStatus
from berb.writing.reference_digest import parse_card_md


def _config(tmp_path: Path, mode: str = "sandbox", **research: Any) -> RCConfig:
    data = {
        "project": {"name": "rc-test", "mode": "docs-first"},
        "research": {"topic": "sparse attention for long documents", "domains": ["ml"], **research},
        "runtime": {"timezone": "UTC"},
        "notifications": {"channel": "local"},
        "knowledge_base": {"backend": "markdown", "root": str(tmp_path / "kb")},
        "llm": {
            "provider": "openai-compatible",
            "base_url": "http://localhost:1234/v1",
            "api_key_env": "RC_TEST_KEY",
            "primary_model": "fake-model",
        },
        "web_search": {"enabled": False},
        "perplexity": {"enabled": False},
        "experiment": {"mode": mode, "benchmark_agent": {"enabled": False}},
    }
    return RCConfig.from_dict(data, project_root=tmp_path, check_paths=False, check_security=False)


class _LLM:
    """Answers each prompt with ``reply(prompt)``; keeps the prompts."""

    def __init__(self, reply: Any) -> None:
        self.config = SimpleNamespace(base_url="http://localhost:1234/v1", timeout_sec=60)
        self.reply = reply
        self.prompts: list[str] = []

    def chat(self, messages: list[dict[str, str]], **_: Any) -> SimpleNamespace:
        self.prompts.append(messages[-1]["content"])
        return SimpleNamespace(content=self.reply(messages[-1]["content"]), finish_reason="stop")


def _stage(tmp_path: Path, number: int) -> tuple[Path, Path]:
    run_dir = tmp_path / "run"
    stage_dir = run_dir / f"stage-{number:02d}"
    stage_dir.mkdir(parents=True)
    return run_dir, stage_dir


def _put(run_dir: Path, stage: int, name: str, text: str) -> None:
    path = run_dir / f"stage-{stage:02d}" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --- Stage 2 ---------------------------------------------------------------


@pytest.mark.parametrize("suggestion", ["Sparse attention for legal contracts", None])
def test_weak_topic_score_and_suggestion_are_recorded(tmp_path: Path, suggestion) -> None:
    run_dir, stage_dir = _stage(tmp_path, 2)
    verdict = {"overall": 3, "suggestion": suggestion}
    llm = _LLM(lambda p: json.dumps(verdict) if "Score 1-10" in p else "# Tree")
    rc_executor._execute_problem_decompose(
        stage_dir, run_dir, _config(tmp_path), AdapterBundle(), llm=llm
    )
    assert json.loads((stage_dir / "topic_evaluation.json").read_text("utf-8")) == verdict


# --- Stage 4 ---------------------------------------------------------------


def _collect(tmp_path: Path, monkeypatch, papers: list[Paper], **research: Any):
    monkeypatch.setattr(
        "berb.literature.search.search_papers_multi_query", lambda *a, **k: list(papers)
    )
    run_dir, stage_dir = _stage(tmp_path, 4)
    rc_executor._execute_literature_collect(
        stage_dir, run_dir, _config(tmp_path, **research), AdapterBundle()
    )
    rows = [
        json.loads(line)
        for line in (stage_dir / "candidates.jsonl").read_text("utf-8").splitlines()
    ]
    bib = (stage_dir / "references.bib").read_text("utf-8")
    return rows, re.findall(r"^@\w+\{([^,]+),", bib, re.MULTILINE), bib


def _paper(title: str, author: str = "Wei Zhang", year: int = 2024) -> Paper:
    return Paper(paper_id=title, title=title, authors=(Author(author),), year=year)


def test_papers_with_the_same_derived_key_get_their_own_keys(tmp_path, monkeypatch) -> None:
    papers = [
        _paper("Sparse attention at scale"),
        _paper("Sparse transformers for text", author="Li Zhang"),
        _paper("Sparse retrieval", author="Hao Zhang"),
    ]
    rows, keys, bib = _collect(tmp_path, monkeypatch, papers)
    assert len(set(keys)) == len(keys)
    by_title = {r["title"]: r["cite_key"] for r in rows}
    for paper in papers:
        entry = bib.split("{" + by_title[paper.title] + ",")[1].split("\n@")[0]
        assert paper.title in entry


def test_uploaded_and_foundational_papers_can_be_cited(tmp_path, monkeypatch) -> None:
    pdf = tmp_path / "mine.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    upload = {
        "title": "My own sparse attention study",
        "authors": [{"name": "Maria Rossi"}],
        "cite_key": "rossi2026my",
        "year": 0,
        "url": str(pdf),
        "source": "upload",
        "is_uploaded": True,
    }
    monkeypatch.setattr("berb.literature.pdf_ingestor.ingest_pdfs", lambda *a, **k: [upload])
    rows, keys, bib = _collect(
        tmp_path, monkeypatch, [_paper("Sparse attention")], uploaded_file_paths=[str(pdf)]
    )
    assert any(r["source"] == "seminal_library" for r in rows)  # the topic matches one
    assert {r["cite_key"] for r in rows} == set(keys)
    assert str(tmp_path) not in bib
    assert "source={upload}" in bib.split("{rossi2026my,")[1].split("\n@")[0]


def test_one_paper_found_under_two_spellings_is_one_reference(tmp_path, monkeypatch) -> None:
    papers = [
        _paper("BERT: Pre-training of Deep Transformers"),
        _paper("BERT Pre-training of deep transformers"),
        _paper("\u039c\u03b5\u03bb\u03ad\u03c4\u03b7 \u03b3\u03bb\u03ce\u03c3\u03c3\u03b1\u03c2 2"),
        _paper("\u0391\u03bd\u03ac\u03bb\u03c5\u03c3\u03b7 \u03bb\u03cc\u03b3\u03bf\u03c5 2"),
    ]
    rows, keys, _ = _collect(tmp_path, monkeypatch, papers)
    titles = [r["title"] for r in rows if r["source"] != "seminal_library"]
    assert titles == [papers[0].title, papers[2].title, papers[3].title]
    assert {r["cite_key"] for r in rows} == set(keys)


def test_same_doi_under_two_titles_is_one_reference(tmp_path, monkeypatch) -> None:
    papers = [
        Paper(paper_id=t, title=t, authors=(Author("Wei Zhang"),), year=2024, doi=doi)
        for t, doi in (("Sparse nets", "10.1/AB"), ("Sparse nets (extended)", "10.1/ab"))
    ]
    rows, _, _ = _collect(tmp_path, monkeypatch, papers)
    assert [r["title"] for r in rows if r["source"] != "seminal_library"] == ["Sparse nets"]


def test_foundational_paper_authors_are_valid_bibtex(tmp_path, monkeypatch) -> None:
    seed = {"title": "Layer Normalization", "authors": "Ba et al.", "year": 2016}
    monkeypatch.setattr(
        "berb.data.load_seminal_papers", lambda _: [{**seed, "cite_key": "ba2016layer"}]
    )
    _, _, bib = _collect(tmp_path, monkeypatch, [_paper("Sparse attention")])
    assert "author={Ba and others}" in bib


@pytest.mark.parametrize("scholar_finds_papers", [True, False])
def test_papers_a_model_made_up_do_not_join_real_references(
    tmp_path, monkeypatch, scholar_finds_papers
) -> None:
    real = _paper("A real sparse paper")
    found = SimpleNamespace(title=real.title, to_literature_paper=lambda: real)
    result = SimpleNamespace(
        scholar_papers=[found] if scholar_finds_papers else [],
        web_results=[],
        crawled_pages=[],
        to_context_string=lambda **_: "",
        to_dict=dict,
    )
    agent = SimpleNamespace(search_and_extract=lambda *a, **k: result)
    monkeypatch.setattr("berb.web.agent.WebSearchAgent", lambda **_: agent)
    monkeypatch.setattr("berb.data.load_seminal_papers", lambda _: [])
    monkeypatch.setattr("berb.literature.search.search_papers_multi_query", lambda *a, **k: [])
    made_up = {"title": "Made up", "cite_key": "ghost2023made", "authors": ["A Ghost"]}
    config = _config(tmp_path)
    config = replace(config, web_search=replace(config.web_search, enabled=True))
    run_dir, stage_dir = _stage(tmp_path, 4)
    rc_executor._execute_literature_collect(
        stage_dir,
        run_dir,
        config,
        AdapterBundle(),
        llm=_LLM(lambda _: json.dumps({"candidates": [made_up]})),
    )
    bib = (stage_dir / "references.bib").read_text("utf-8")
    assert ("ghost2023made" in bib) is not scholar_finds_papers


# --- Stage 6 ---------------------------------------------------------------


def _shortlist(run_dir: Path, n: int) -> list[str]:
    titles = [f"Paper number {i}" for i in range(n)]
    rows = [
        {"title": t, "cite_key": f"li20{i:02d}x", "abstract": f"Abstract {i}."}
        for i, t in enumerate(titles)
    ]
    _put(run_dir, 5, "shortlist.jsonl", "\n".join(json.dumps(r) for r in rows))
    return titles


def _cards_for(prompt: str) -> str:
    """Cards for the papers in the prompt, numbered from 1 in every answer."""
    titles = re.findall(r'"title": "(Paper number \d+)"', prompt)
    return json.dumps(
        {"cards": [{"card_id": f"card_{i}", "title": t} for i, t in enumerate(titles, 1)]}
    )


def _saved_cards(stage_dir: Path) -> list[dict[str, str]]:
    files = sorted((stage_dir / "cards").glob("*.md"))
    return [parse_card_md(p.read_text("utf-8")) for p in files]


def test_every_batch_keeps_its_cards(tmp_path: Path) -> None:
    run_dir, stage_dir = _stage(tmp_path, 6)
    titles = _shortlist(run_dir, 15)
    rc_executor._execute_knowledge_extract(
        stage_dir, run_dir, _config(tmp_path), AdapterBundle(), llm=_LLM(_cards_for)
    )
    # In shortlist order: stage 7 reads the first 24 files.
    assert [c["title"] for c in _saved_cards(stage_dir)] == titles


@pytest.mark.parametrize("failing", ["every batch", "Paper number 7"])
def test_papers_of_a_failed_batch_keep_their_own_abstract(tmp_path: Path, failing: str) -> None:
    def reply(prompt: str) -> str:
        if failing == "every batch" or failing in prompt:
            raise RuntimeError("unavailable")
        return _cards_for(prompt)

    run_dir, stage_dir = _stage(tmp_path, 6)
    (stage_dir / "cards").mkdir()
    (stage_dir / "cards" / "card-1.md").write_text("# From an earlier attempt", "utf-8")
    titles = _shortlist(run_dir, 12)
    result = rc_executor._execute_knowledge_extract(
        stage_dir, run_dir, _config(tmp_path), AdapterBundle(), llm=_LLM(reply)
    )
    assert result.status is StageStatus.DONE
    cards = {c["title"]: c for c in _saved_cards(stage_dir)}
    assert list(cards) == titles  # in shortlist order: stage 7 reads 24 files
    assert (cards[titles[7]]["findings"], cards[titles[7]]["cite_key"]) == (
        "Abstract 7.",
        "li2007x",
    )
    assert "Template" not in str(cards)


@pytest.mark.parametrize("cards", [[], [{"card_id": "card_1", "problem": "no title"}]])
def test_unusable_cards_are_replaced_by_the_abstracts(tmp_path: Path, cards) -> None:
    run_dir, stage_dir = _stage(tmp_path, 6)
    titles = _shortlist(run_dir, 7)
    llm = _LLM(lambda _: json.dumps({"cards": cards}))
    rc_executor._execute_knowledge_extract(
        stage_dir, run_dir, _config(tmp_path), AdapterBundle(), llm=llm
    )
    saved = _saved_cards(stage_dir)
    assert [(c["title"], c["findings"]) for c in saved] == [
        (t, f"Abstract {i}.") for i, t in enumerate(titles)
    ]


def test_a_paper_the_model_left_out_keeps_its_place(tmp_path: Path) -> None:
    def reply(prompt: str) -> str:
        cards = json.loads(_cards_for(prompt))["cards"]
        return json.dumps({"cards": [c for c in cards if c["title"] != "Paper number 1"]})

    run_dir, stage_dir = _stage(tmp_path, 6)
    titles = _shortlist(run_dir, 10)
    rc_executor._execute_knowledge_extract(
        stage_dir, run_dir, _config(tmp_path), AdapterBundle(), llm=_LLM(reply)
    )
    saved = [c["title"] for c in _saved_cards(stage_dir)]
    assert sorted(saved[:5]) == titles[:5] and saved[5:] == titles[5:]


def test_a_retitled_card_does_not_double_its_paper(tmp_path: Path) -> None:
    def reply(prompt: str) -> str:
        cards = json.loads(_cards_for(prompt))["cards"]
        return json.dumps({"cards": [{**c, "title": f"On {c['title']}"} for c in cards]})

    run_dir, stage_dir = _stage(tmp_path, 6)
    _shortlist(run_dir, 5)
    rc_executor._execute_knowledge_extract(
        stage_dir, run_dir, _config(tmp_path), AdapterBundle(), llm=_LLM(reply)
    )
    assert len(_saved_cards(stage_dir)) == 5


# --- Stage 7 ---------------------------------------------------------------


def test_field_history_reaches_the_newest_papers(tmp_path: Path) -> None:
    run_dir, stage_dir = _stage(tmp_path, 7)
    rows = [{"title": f"Study {y}-{i}", "year": y} for y in range(2016, 2026) for i in range(20)]
    _put(run_dir, 4, "candidates.jsonl", "\n".join(json.dumps(r) for r in rows))
    llm = _LLM(lambda _: "text")
    rc_executor._execute_synthesis(stage_dir, run_dir, _config(tmp_path), AdapterBundle(), llm=llm)
    years = [int(y) for y in re.findall(r"^- \((\d{4})\)", llm.prompts[0], re.MULTILINE)]
    assert (years[0], years[-1]) == (2016, 2025) and years == sorted(years)


# --- Stage 9 ---------------------------------------------------------------

_PLAN = {
    "baselines": {f"dense_{i}": {"implementation_spec": {"class_name": f"D{i}"}} for i in range(4)},
    "proposed_methods": {
        f"sparse_{i}": {"implementation_spec": {"class_name": f"S{i}"}} for i in range(6)
    },
    "ablations": {f"no_part_{i}": {"removes": f"part {i}"} for i in range(4)},
    "datasets": ["synthetic"],
}


def _design(tmp_path: Path, plan: dict[str, Any], hardware=None, mode: str = "sandbox"):
    run_dir, stage_dir = _stage(tmp_path, 9)
    _put(run_dir, 8, "hypotheses.md", "## Hypothesis 1\nSparse beats dense.")
    if hardware:
        _put(run_dir, 1, "hardware_profile.json", json.dumps(hardware))
    llm = _LLM(lambda _: yaml.dump(plan))
    rc_executor._execute_experiment_design(
        stage_dir, run_dir, _config(tmp_path, mode), AdapterBundle(), llm=llm
    )
    return yaml.safe_load((stage_dir / "exp_plan.yaml").read_text("utf-8")), llm.prompts[0]


def test_trimmed_plan_keeps_the_condition_names(tmp_path: Path) -> None:
    saved, _ = _design(tmp_path, _PLAN)
    for section in ("baselines", "proposed_methods", "ablations"):
        for item in saved[section]:
            assert any(name in str(item) for name in _PLAN[section]), (section, item)


def test_design_prompt_describes_the_detected_hardware(tmp_path: Path) -> None:
    cpu = {"has_gpu": False, "gpu_type": "cpu", "gpu_name": "CPU only", "vram_mb": None}
    _, prompt = _design(tmp_path, _PLAN, {**cpu, "warning": "No GPU detected."})
    assert "- GPU: CPU only\n- No GPU detected." in prompt and "RTX 6000" not in prompt


def test_design_prompt_does_not_give_a_remote_run_this_computers_hardware(tmp_path: Path) -> None:
    cpu = {"has_gpu": False, "gpu_type": "cpu", "gpu_name": "CPU only", "vram_mb": None}
    _, prompt = _design(tmp_path, _PLAN, cpu, mode="ssh_remote")
    assert "- GPU: unknown" in prompt and "CPU only" not in prompt


# --- Stage 23 --------------------------------------------------------------


@pytest.mark.parametrize("cite", ["[good2020a, off2021b]", "[good2020a; off2021b]"])
def test_dropped_reference_leaves_grouped_citations(tmp_path, monkeypatch, cite) -> None:
    run_dir, stage_dir = _stage(tmp_path, 23)
    keys = ("good2020a", "off2021b")
    bib = "\n\n".join(f"@article{{{k},\n  title = {{T {k}}},\n}}" for k in keys)
    _put(run_dir, 22, "references.bib", bib)
    _put(run_dir, 22, "paper_final.md", f"# T\n\nPrior work {cite} exists.\n")
    results = [CitationResult(k, f"T {k}", VerifyStatus.VERIFIED, 0.9, "doi") for k in keys]
    report = VerificationReport(total=2, verified=2, results=results)
    monkeypatch.setattr("berb.literature.verify.verify_citations", lambda *a, **k: report)
    llm = _LLM(lambda _: json.dumps({"good2020a": 0.9, "off2021b": 0.1}))
    rc_executor._execute_citation_verify(
        stage_dir, run_dir, _config(tmp_path), AdapterBundle(), llm=llm
    )
    verified_bib = (stage_dir / "references_verified.bib").read_text("utf-8")
    assert "good2020a" in verified_bib and "off2021b" not in verified_bib
    assert "work [good2020a] exists" in (stage_dir / "paper_final_verified.md").read_text("utf-8")


def test_seminal_papers_ignore_keywords_inside_other_words():
    from berb.data import load_seminal_papers

    assert load_seminal_papers("Organ transplant outcomes in disease") == []
    assert load_seminal_papers("CycleGAN")
