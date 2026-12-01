"""PaperOrchestra PR4: Related Work reference digests and citation coverage."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from berb.config import RCConfig, RelatedWorkConfig
from berb.pipeline.stage_impls import _paper_writing as pw
from berb.writing import reference_digest as _rd
from berb.writing.reference_digest import (
    CoverageReport,
    build_digests,
    coverage_directives,
    coverage_report,
    digest_block,
    index_cards,
    parse_card_md,
    section_body,
)

CARD_WITH_KEY = """# Deep Residual Learning

## Cite_Key
he2016deep

## Method
Residual connections between layers.

## Findings
152-layer nets train well and win ILSVRC 2015.
"""
CARD_NO_KEY = """# Attention Is All You Need!

## Cite_Key


## Method
Template method summary

## Findings
Self-attention alone matches recurrent models.
"""
CANDIDATES = [
    {"cite_key": "he2016deep", "title": "Deep Residual Learning", "abstract": "Abs A."},
    {"cite_key": "vaswani2017attention", "title": "Attention is all you need", "abstract": ""},
    {"cite_key": "smith2020x", "title": "X", "abstract": "We study X. It works well. More."},
    {"cite_key": "seminal1", "title": "Old", "abstract": "Foundational paper on a, b."},
    {"title": "no key"},
]


def _cards() -> dict[str, Any]:
    return index_cards([parse_card_md(CARD_WITH_KEY), parse_card_md(CARD_NO_KEY)])


def test_parse_card_md_sections_and_title() -> None:
    card = parse_card_md(CARD_WITH_KEY)
    assert card["title"] == "Deep Residual Learning"
    assert card["cite_key"] == "he2016deep"
    assert card["findings"].startswith("152-layer")
    assert parse_card_md(CARD_NO_KEY)["cite_key"] == ""


def test_digest_priority_card_then_abstract_then_none() -> None:
    d = {
        x.cite_key: x
        for x in build_digests(CANDIDATES, _cards(), None, gist_chars=500, max_refs=40)
    }
    assert d["he2016deep"].source == "card"
    assert d["he2016deep"].gist.startswith("152-layer")  # findings before method
    # No cite_key in the card: matched by normalised title; template method dropped.
    assert d["vaswani2017attention"].source == "card"
    assert d["vaswani2017attention"].gist == "Self-attention alone matches recurrent models."
    assert d["smith2020x"].source == "abstract"
    assert d["seminal1"].source == "none" and d["seminal1"].gist == ""  # stub abstract
    assert len(d) == 4  # the keyless candidate is skipped


def test_digest_verified_filter_cap_and_truncation() -> None:
    digests = build_digests(
        CANDIDATES, _cards(), {"smith2020x", "seminal1"}, gist_chars=20, max_refs=1
    )
    assert [x.cite_key for x in digests] == ["smith2020x"]  # gist-bearing refs first
    assert digests[0].gist == "We study X."  # cut at the sentence end
    assert build_digests(CANDIDATES, {}, None, gist_chars=500, max_refs=0) == ()


def test_digest_block_text() -> None:
    digests = build_digests(CANDIDATES, _cards(), None, gist_chars=500, max_refs=40)
    block = digest_block(digests, min_related_work_cites=12)
    assert "[he2016deep] Deep Residual Learning | GIST: 152-layer" in block
    assert "[seminal1]" not in block
    assert "at least 12 distinct references" in block
    assert digest_block([], min_related_work_cites=12) == ""
    # Gists are untrusted data; the rules sit after the envelope closes.
    assert "(reference digests)" in block
    assert block.index("(end reference digests)") < block.index("RELATED WORK RULES")


DRAFT = """## Introduction
Intro [a2020x].

## Related Work
### Theme one
See [b2021y, c2022z].
### Theme two
And [d2023w].

## Method
Uses [e2024v].
"""


def test_section_body_includes_subsections_only() -> None:
    body = section_body(DRAFT, "related work")
    assert body is not None
    assert "[d2023w]" in body and "[e2024v]" not in body and "[a2020x]" not in body


def test_coverage_maths() -> None:
    r = coverage_report(DRAFT, ["b2021y", "zz2020q", "a2020x", "b2021y", "yy2019p"])
    assert (r.unique_cited, r.rw_cited) == (5, 3)
    assert r.shortlist_ratio == 2 / 4  # duplicates collapse
    assert r.unused == ("zz2020q", "yy2019p")
    assert coverage_report(DRAFT, []).shortlist_ratio == 1.0


def test_coverage_directive_text() -> None:
    r = CoverageReport(unique_cited=10, rw_cited=9, shortlist_ratio=0.3, unused=("k1", "k2"))
    (msg,) = coverage_directives(r, min_shortlist_coverage=0.5, min_related_work_cites=15)
    assert msg == (
        "Related Work cites 9 works; cite at least 15. The paper cites 30% of the "
        "screened literature (target 50%). These screened works are available in the "
        "bibliography and may be cited: [k1], [k2]."
    )
    ok = CoverageReport(unique_cited=30, rw_cited=15, shortlist_ratio=0.5, unused=())
    assert coverage_directives(ok, min_shortlist_coverage=0.5, min_related_work_cites=15) == []


def test_directive_matches_stage19_citation_rule() -> None:
    """The stage 19 prompt must allow keys a MANDATORY QUALITY FIX names as available."""
    from berb.prompts import PromptManager

    user = (
        PromptManager()
        .for_stage(
            "paper_revision",
            writing_structure="",
            topic_constraint="",
            draft="d",
            reviews="r",
        )
        .user
    )
    assert "listed under MANDATORY QUALITY FIXES as available in the bibliography" in user
    r = CoverageReport(unique_cited=1, rw_cited=None, shortlist_ratio=0.0, unused=("k1",))
    (msg,) = coverage_directives(r, min_shortlist_coverage=0.5, min_related_work_cites=15)
    assert "available in the bibliography" in msg


def test_missing_related_work_heading_is_not_zero() -> None:
    draft = "## Introduction\nIntro [a2020x].\n\n## Background\nSee [b2021y]."
    assert section_body(draft, "related work") is None
    r = coverage_report(draft, ["a2020x"])
    assert r.rw_cited is None
    assert coverage_directives(r, min_shortlist_coverage=0.5, min_related_work_cites=15) == []
    assert coverage_report("## Related Work\n\n## Method\n", []).rw_cited == 0


def test_template_stub_is_exact_match_only() -> None:
    card = parse_card_md(
        "# P\n\n## Method\nTemplate matching on CT scans.\n\n## Findings\nTemplate key finding\n"
    )
    assert _rd._card_gist(card) == "Template matching on CT scans."


def test_card_heading_inside_content_does_not_split_sections() -> None:
    card = parse_card_md(
        "# P\n\n## Findings\nIt works.\n## Notes on ablations\nStill a finding.\n\n## Method\nM.\n"
    )
    assert "Still a finding." in card["findings"]
    assert card["method"] == "M."
    assert "notes on ablations" not in card


def test_ranked_shortlist_keys_normalises_titles_and_bad_scores() -> None:
    shortlist = [
        {"title": "Attention Is All You Need!", "relevance_score": "high"},
        {"cite_key": "he2016deep", "relevance_score": 0.4},
        {"cite_key": "nan2020x", "relevance_score": float("nan")},
        {"cite_key": "top2021y", "relevance_score": "0.9"},
    ]
    assert _rd.ranked_shortlist_keys(shortlist, CANDIDATES, None) == [
        "top2021y",
        "he2016deep",
        "vaswani2017attention",
        "nan2020x",
    ]
    assert _rd.ranked_shortlist_keys(shortlist, CANDIDATES, {"he2016deep"}) == ["he2016deep"]


# --- stage 17 shells ----------------------------------------------------------


def _run_dir(tmp_path: Path) -> Path:
    run = tmp_path / "run"
    (run / "stage-06" / "cards").mkdir(parents=True)
    (run / "stage-06" / "cards" / "card-1.md").write_text(CARD_WITH_KEY, encoding="utf-8")
    (run / "stage-05").mkdir()
    shortlist = [
        {"title": "X", "relevance_score": 0.9},  # no cite_key: resolved via title
        {"cite_key": "he2016deep", "relevance_score": 0.5},
        {"cite_key": "unverified2020", "relevance_score": 0.99},
    ]
    (run / "stage-05" / "shortlist.jsonl").write_text(
        "\n".join(json.dumps(r) for r in shortlist), encoding="utf-8"
    )
    return run


CAND_TEXT = "\n".join(json.dumps(r) for r in CANDIDATES)


def test_stage_digest_block_reads_cards(tmp_path: Path) -> None:
    block = pw._related_work_digest_block(_run_dir(tmp_path), CAND_TEXT, None, RelatedWorkConfig())
    assert "GIST: 152-layer" in block and "at least 15" in block


def test_stage_coverage_directives(tmp_path: Path) -> None:
    run = _run_dir(tmp_path)
    verified = {"he2016deep", "smith2020x"}
    (msg,) = pw._coverage_directives(
        run, "## Related Work\nOnly [he2016deep].", CAND_TEXT, verified, RelatedWorkConfig()
    )
    assert "may be cited: [smith2020x]." in msg  # title-mapped; unverified key dropped
    assert (
        pw._coverage_directives(
            run,
            "",
            "",
            None,
            RelatedWorkConfig(min_related_work_cites=0, min_shortlist_coverage=0.0),
        )
        == []
    )


def test_validate_draft_quality_appends_extra_directives(tmp_path: Path) -> None:
    out = pw._validate_draft_quality(
        "## Intro\ntext", stage_dir=tmp_path, extra_directives=["COVER"]
    )
    assert out["revision_directives"][-1] == "COVER"
    saved = json.loads((tmp_path / "draft_quality.json").read_text(encoding="utf-8"))
    assert "COVER" in saved["revision_directives"]


def test_write_paper_sections_sends_digests_to_call1_only() -> None:
    from berb.llm.client import LLMResponse
    from berb.prompts import PromptManager

    users: list[str] = []

    class _LLM:
        def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResponse:
            users.append(messages[-1]["content"])
            return LLMResponse(content="## Section\ntext", model="fake")

    pw._write_paper_sections(
        llm=_LLM(),  # type: ignore[arg-type]
        pm=PromptManager(),
        preamble="p",
        topic_constraint="",
        exp_metrics_instruction="",
        citation_instruction="",
        outline="o",
        related_work_instruction="DIGESTS-HERE",
    )
    assert len(users) == 3
    assert "DIGESTS-HERE" in users[0]
    assert not any("DIGESTS-HERE" in u for u in users[1:])


def test_related_work_config_parsing(tmp_path: Path) -> None:
    data: dict[str, Any] = {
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
            "refinement": {"enabled": True},
            "related_work": {"grounded": True, "min_shortlist_coverage": 7, "gist_chars": 3},
        },
    }
    cfg = RCConfig.from_dict(data, project_root=tmp_path, check_paths=False, check_security=False)
    rw = cfg.writing.related_work
    assert rw.grounded and not rw.coverage
    assert rw.min_shortlist_coverage == 1.0 and rw.gist_chars == 50  # clamped
    assert cfg.writing.refinement.enabled  # sibling section still parsed
