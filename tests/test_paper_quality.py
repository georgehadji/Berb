"""PaperOrchestra PR3: citation metrics, order-swapped judge, `berb eval` CLI."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from berb.benchmarks.paper_quality import (
    Ref,
    SxSResult,
    Winner,
    citation_prf,
    llm_judge,
    refs_from_bibtex,
    same_paper,
    summarize,
    sxs,
    wilson_interval,
)
from berb.cli import main

BIB_REF = """
@article{a, title={Attention Is All You Need}, doi={10.1/AAA}}
@article{b, title={Deep Residual Learning for Image Recognition}, eprint={1512.03385}}
@article{c, title={Adam: A Method for Stochastic Optimization}}
@article{d, title={Batch Normalization Accelerating Deep Network Training}}
"""
BIB_GEN = """
@article{x1, title={Totally different title}, doi={https://doi.org/10.1/aaa}}
@article{x2, title={ResNet}, url={https://arxiv.org/abs/1512.03385v2}}
@article{x3, title={Adam: A Method for Stochastic Optimization!}}
@article{x4, title={Unrelated Noise Paper}}
"""


def test_refs_normalise_doi_and_arxiv() -> None:
    gen = {r.key: r for r in refs_from_bibtex(BIB_GEN)}
    assert gen["x1"].doi == "10.1/aaa"
    assert gen["x2"].arxiv == "1512.03385"


def test_same_paper_resolution_order() -> None:
    assert same_paper(Ref("1", "x", doi="10.1/a"), Ref("2", "y", doi="10.1/a"))
    assert not same_paper(Ref("1", "same", doi="10.1/a"), Ref("2", "same", doi="10.1/b"))
    assert same_paper(Ref("1", "x", arxiv="1.1"), Ref("2", "y", arxiv="1.1"))
    assert same_paper(Ref("1", "Adam Optimizer Paper"), Ref("2", "adam optimizer paper!"))
    assert not same_paper(Ref("1", ""), Ref("2", ""))


def test_citation_prf_with_p0_split() -> None:
    s = citation_prf(refs_from_bibtex(BIB_GEN), refs_from_bibtex(BIB_REF), p0={"a", "d"})
    assert s.precision == pytest.approx(3 / 4)  # x1, x2, x3 match; x4 does not
    assert s.recall == pytest.approx(3 / 4)  # d is missed
    assert s.f1 == pytest.approx(0.75)
    assert s.p0_recall == pytest.approx(0.5)  # a hit, d missed
    assert s.p1_recall == pytest.approx(1.0)  # b, c hit


def test_citation_prf_empty_and_no_p0() -> None:
    s = citation_prf([], refs_from_bibtex(BIB_REF))
    assert (s.precision, s.recall, s.f1, s.p0_recall) == (0.0, 0.0, 0.0, None)
    assert citation_prf([], []).p1_recall is None


def _judge(always: str):
    return lambda first, second: always


def test_sxs_consistent_winner_counts() -> None:
    # Judge prefers whichever text contains "good", regardless of position.
    def judge(first: str, second: str) -> str:
        return "first" if "good" in first else "second"

    r = sxs("good paper", "bad paper", judge=judge)
    assert r.winner is Winner.A and not r.position_flip
    assert sxs("bad", "good", judge=judge).winner is Winner.B


def test_sxs_position_bias_becomes_tie_and_flip() -> None:
    r = sxs("a", "b", judge=_judge("first"))  # always picks slot 1
    assert r.winner is Winner.TIE and r.position_flip
    assert (r.order_ab, r.order_ba) == (Winner.A, Winner.B)


def test_sxs_tie_verdicts_are_not_flips() -> None:
    r = sxs("a", "b", judge=_judge("tie"))
    assert r.winner is Winner.TIE and not r.position_flip


def test_summarize_and_wilson() -> None:
    res = [
        SxSResult(Winner.A, Winner.A, Winner.A, False),
        SxSResult(Winner.A, Winner.A, Winner.A, False),
        SxSResult(Winner.B, Winner.B, Winner.B, False),
        SxSResult(Winner.TIE, Winner.A, Winner.B, True),
    ]
    s = summarize(res)
    assert (s.a_wins, s.b_wins, s.ties) == (2, 1, 1)
    assert s.flip_rate == 0.25 and s.a_win_rate == pytest.approx(2 / 3)
    lo, hi = s.a_win_ci
    assert 0 < lo < 2 / 3 < hi < 1
    assert wilson_interval(0, 0) == (0.0, 1.0)
    assert wilson_interval(10, 10)[1] == 1.0


def test_llm_judge_parses_json_and_defaults_to_tie() -> None:
    class _LLM:
        def __init__(self, text: str) -> None:
            self.text, self.kwargs = text, {}

        def chat(self, messages: Any, **kwargs: Any) -> Any:
            self.kwargs = kwargs
            return type("R", (), {"content": self.text})()

    llm = _LLM('```json\n{"winner": "Second"}\n```')
    assert llm_judge(llm, model="m")("a", "b") == "second"
    assert llm.kwargs == {"temperature": 0.0, "model": "m"}
    assert llm_judge(_LLM("garbage"))("a", "b") == "tie"
    assert llm_judge(_LLM('{"winner": "banana"}'))("a", "b") == "tie"


def test_cli_citations(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    g, r = tmp_path / "g.bib", tmp_path / "r.bib"
    g.write_text(BIB_GEN, encoding="utf-8")
    r.write_text(BIB_REF, encoding="utf-8")
    rc = main(["eval", "citations", "--generated", str(g), "--reference", str(r), "--p0", "a,d"])
    assert rc == 0
    assert '"p0_recall": 0.5' in capsys.readouterr().out


def test_cli_sxs_dry_run_and_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    a, b = tmp_path / "a.md", tmp_path / "b.md"
    a.write_text("A", encoding="utf-8")
    b.write_text("B", encoding="utf-8")
    assert main(["eval", "sxs", "--a", str(a), "--b", str(b), "--dry-run"]) == 0
    assert "2 judge call(s)" in capsys.readouterr().out
    assert main(["eval", "sxs", "--a", str(a), "--b", str(b), str(b), "--dry-run"]) == 1
    assert main(["eval", "sxs", "--a", str(a), "--b", "missing.md", "--dry-run"]) == 1
    assert main(["eval"]) == 1
