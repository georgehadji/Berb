"""Stages 16-17: Paper outline and paper draft generation."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from math import log
from pathlib import Path
from typing import Any

from berb.adapters import AdapterBundle
from berb.config import RCConfig, RelatedWorkConfig
from berb.experiment.julia import read_sources
from berb.experiment.sandbox import statements_block
from berb.integrity import (
    Anchor,
    ClaimManifest,
    ClaimRecord,
    ClaimType,
    ClaimVerdict,
    check_causal_overclaim,
    detect_uncited,
    make_anchor,
    split_sentences,
)
from berb.integrity import VerifiedEvidenceRegistry as _IntegrityRegistry  # noqa: N814
from berb.integrity.findings import Finding
from berb.integrity.revision_guard import bracket_cite_keys
from berb.literature import targeted as _tc
from berb.literature.models import Paper
from berb.literature.novelty import CLOSEST_PAPERS
from berb.literature.search import _dicts_to_papers, _normalise_title, search_papers
from berb.literature.verify import parse_bibtex_entries
from berb.llm.client import LLMClient
from berb.pipeline._domain import _detect_domain, is_numerical_study
from berb.pipeline._helpers import (
    StageResult,
    _build_context_preamble,
    _chat_with_prompt,
    _default_paper_outline,
    _get_evolution_overlay,
    _read_best_analysis,
    _read_prior_artifact,
    _safe_json_loads,
    _utcnow_iso,
)
from berb.pipeline._io_helpers import (
    TARGETED_MERGE_FILES,
    _find_prior_file,
    _is_archived_stage_path,
    _read_beside_hypotheses,
    _run_crashed,
    _stage_rank,
)
from berb.pipeline._prompt_helpers import _extract_topic_keywords
from berb.pipeline.contracts import StageContract
from berb.pipeline.registry import register_stage
from berb.pipeline.stage_impls._citations import _remove_bibtex_entries
from berb.pipeline.stages import Stage, StageStatus
from berb.prompts import PromptManager
from berb.writing import paper_plan as _pp
from berb.writing import reference_digest as _rd
from berb.writing.anti_ai import AntiAIEncoder

logger = logging.getLogger(__name__)

# Words that mark a sentence with a number as a comparison.
_COMPARATIVE_WORDS = (
    "outperform",
    "improve",
    "better",
    "worse",
    "higher",
    "lower",
    "faster",
    "vs.",
    "versus",
    "compared",
    "gain",
    "superior",
    "advantage",
    "outperformed",
)


@register_stage(
    stage=Stage.PAPER_OUTLINE,
    depends_on=frozenset({Stage.RESULT_ANALYSIS, Stage.RESEARCH_DECISION}),
    contract=StageContract(
        stage=Stage.PAPER_OUTLINE,
        input_files=("analysis.md", "decision.md"),
        output_files=("outline.md",),
        dod="Complete paper outline with section-level detail",
        error_code="E16_OUTLINE_FAIL",
    ),
)
def _execute_paper_outline(
    stage_dir: Path,
    run_dir: Path,
    config: RCConfig,
    adapters: AdapterBundle,
    *,
    llm: LLMClient | None = None,
    prompts: PromptManager | None = None,
) -> StageResult:
    analysis = _read_best_analysis(run_dir)
    decision = _read_prior_artifact(run_dir, "decision.md") or ""
    preamble = _build_context_preamble(
        config,
        run_dir,
        include_analysis=True,
        include_decision=True,
        include_experiment_data=True,
        include_closest_work=True,
    )
    preamble += _run_statements(run_dir)

    # A --from-stage re-run must not leave an earlier merge: it would shadow
    # stage 4's bibliography for every later reader.
    for _stale in TARGETED_MERGE_FILES:
        (stage_dir / _stale).unlink(missing_ok=True)
    plan_result: tuple[_pp.PaperPlan, tuple[Finding, ...]] | None = None
    closest_artifacts = _merge_closest_work(stage_dir, run_dir)
    targeted_artifacts: list[str] = []
    if llm is not None:
        _pm = prompts or PromptManager()
        # IMP-20: Pass academic style guide block for outline stage
        try:
            _asg = _pm.block("academic_style_guide")
        except (KeyError, Exception):
            _asg = ""
        _overlay = _get_evolution_overlay(run_dir, "paper_outline")
        _prompt_vars: dict[str, Any] = {
            "evolution_overlay": _overlay,
            "preamble": preamble,
            "topic_constraint": _pm.block("topic_constraint", topic=config.research.topic),
            "feedback": "",
            "analysis": analysis,
            "decision": decision,
            "academic_style_guide": _asg,
        }
        if config.writing.outline.structured:
            try:
                plan_result = _structured_outline(llm, _pm, run_dir, _prompt_vars)
            except Exception:  # noqa: BLE001 - optional; the markdown outline below still runs
                logger.warning("Stage 16: structured outline failed", exc_info=True)
        if config.writing.targeted_citations.enabled:
            if plan_result is None:
                logger.info("Stage 16: targeted citations need a structured outline — skipped")
            else:
                # Merge before rendering: the outline may only name keys that
                # actually reached the bibliography.
                targeted: tuple[_tc.ResolvedHint, ...] = ()
                try:
                    targeted = _resolve_citation_hints(llm, _pm, run_dir, config, plan_result[0])
                except Exception:  # noqa: BLE001 - optional; the outline stands without keys
                    logger.warning("Stage 16: targeted citation lookup failed", exc_info=True)
                try:
                    targeted_artifacts = _write_targeted(stage_dir, run_dir, targeted)
                except Exception:  # noqa: BLE001 - optional; the outline stands without new keys
                    logger.warning(
                        "Stage 16: targeted citation merge failed; keeping the lookup log",
                        exc_info=True,
                    )
                    targeted, targeted_artifacts = _unmerged_targeted(stage_dir, targeted)
                    closest_artifacts = _merge_closest_work(stage_dir, run_dir)
                plan_result = (_with_cite_keys(plan_result[0], targeted), plan_result[1])
        if plan_result is not None:
            outline = plan_result[0].render_markdown()
        else:
            sp = _pm.for_stage("paper_outline", **_prompt_vars)
            resp = _chat_with_prompt(
                llm,
                sp.system,
                sp.user,
                json_mode=sp.json_mode,
                max_tokens=sp.max_tokens,
            )
            outline = resp.content
            # Reasoning models may consume all tokens on CoT — retry with more
            if not outline.strip() and sp.max_tokens:
                logger.warning("Empty outline from LLM — retrying with 2x tokens")
                resp = _chat_with_prompt(
                    llm,
                    sp.system,
                    sp.user,
                    json_mode=sp.json_mode,
                    max_tokens=sp.max_tokens * 2,
                )
                outline = resp.content
            if not outline.strip():
                logger.warning("LLM returned empty outline — using default")
                outline = _default_paper_outline(config.research.topic)
    else:
        outline = _default_paper_outline(config.research.topic)
    (stage_dir / "outline.md").write_text(outline, encoding="utf-8")
    artifacts = ["outline.md", *dict.fromkeys([*targeted_artifacts, *closest_artifacts])]
    # A --from-stage re-run must not leave an earlier plan for stage 17 to read.
    for _stale in ("outline.json", "outline_findings.json"):
        (stage_dir / _stale).unlink(missing_ok=True)
    if plan_result is not None:
        plan, findings = plan_result
        (stage_dir / "outline.json").write_text(plan.model_dump_json(indent=2), encoding="utf-8")
        artifacts.append("outline.json")
        if findings:
            (stage_dir / "outline_findings.json").write_text(
                json.dumps([f.to_dict() for f in findings], indent=2), encoding="utf-8"
            )
            artifacts.append("outline_findings.json")
        logger.info(
            "Stage 16: structured outline — %d sections, %d finding(s)",
            len(plan.sections),
            len(findings),
        )
    return StageResult(
        stage=Stage.PAPER_OUTLINE,
        status=StageStatus.DONE,
        artifacts=tuple(artifacts),
        evidence_refs=("stage-16/outline.md",),
    )


def _pre_draft_text(run_dir: Path, name: str) -> str:
    """Newest copy of *name* up to stage 16, whose start removes its earlier merge.

    ``_read_prior_artifact`` would also find a later stage's copy, or an archive
    of stage 16.
    """
    paths = [
        p
        for p in run_dir.glob(f"stage-*/{name}")
        if 0 <= _stage_rank(p)[0] < 16 or p.parent.name == "stage-16"
    ]
    return max(paths, key=_stage_rank).read_text(encoding="utf-8") if paths else ""


def _known_papers(run_dir: Path) -> dict[str, str]:
    """Citation key by normalised title, for every paper the draft can cite."""
    known: dict[str, str] = {}
    for row in _jsonl_rows(_pre_draft_text(run_dir, "candidates.jsonl")):
        if row.get("title") and row.get("cite_key"):
            known[_normalise_title(str(row["title"]))] = str(row["cite_key"])
    for entry in parse_bibtex_entries(_pre_draft_text(run_dir, "references.bib")):
        if entry.get("title") and entry.get("key"):
            known.setdefault(_normalise_title(entry["title"]), entry["key"])
    return known


def _closest_papers(run_dir: Path) -> list[Paper]:
    """The papers closest to the hypotheses, as stage 8 found them."""
    report = json.loads(_read_beside_hypotheses(run_dir, "novelty_report.json") or "{}")
    # A paper without a quote comes from a web search, and may not exist.
    return _dicts_to_papers(
        [
            match["paper"]
            for hypothesis in report.get("hypotheses", [])
            for match in [m for m in hypothesis["matches"] if m["quotes"]][:CLOSEST_PAPERS]
        ]
    )


_MAX_CITABLE = 40  # about as many as a paper cites


def _citable_rows(run_dir: Path, config: RCConfig) -> list[dict[str, Any]]:
    """The collected papers that the draft may cite, at most about ``_MAX_CITABLE``.

    Stage 4 can collect thousands, most of them off topic. First come those chosen for a
    reason: the shortlist, the closest work and the lookups of the outline. The places left
    go to the papers that share the most words with the topic, where a word counts for less
    the more of the collected papers use it.
    """
    rows = [r for r in _jsonl_rows(_pre_draft_text(run_dir, "candidates.jsonl")) if r]
    if len(rows) <= _MAX_CITABLE:
        return rows
    shortlist = _jsonl_rows(_read_prior_artifact(run_dir, "shortlist.jsonl") or "")
    keys = [*_rd.ranked_shortlist_keys(shortlist, rows, None), *_targeted_keys(run_dir, None)]
    try:
        known = _known_papers(run_dir)
        keys += [known.get(_normalise_title(p.title), "") for p in _closest_papers(run_dir)]
    except Exception:  # noqa: BLE001 - optional, as in _merge_closest_work
        logger.warning("Stage 17: the closest work is unavailable", exc_info=True)
    words = _extract_topic_keywords(config.research.topic, config.research.domains)

    texts = [f"{r.get('title', '')} {r.get('abstract', '')}".lower() for r in rows]
    used = {word: sum(word in text for text in texts) for word in words}
    closeness = {
        str(row.get("cite_key")): sum(log(len(rows) / used[w]) for w in words if w in text)
        for row, text in zip(rows, texts, strict=True)
    }

    def close(row: dict[str, Any]) -> float:
        return closeness[str(row.get("cite_key"))]

    chosen = set(keys)
    first = [r for r in rows if r.get("cite_key") in chosen]
    others = [r for r in rows if r.get("cite_key") not in chosen and close(r)]
    others.sort(key=close, reverse=True)
    return first + others[: max(0, _MAX_CITABLE - len(first))]


def _run_statements(run_dir: Path) -> str:
    """What the run says in words, see ``sandbox.extract_statements``."""
    text = _read_prior_artifact(run_dir, "experiment_summary.json") or ""
    return statements_block(_safe_json_loads(text, {}))


def _write_merged(stage_dir: Path, run_dir: Path, papers: Sequence[Paper]) -> list[str]:
    """Add *papers* to the set the draft can cite. Returns the files written."""
    for name, merge in (
        ("candidates.jsonl", _tc.merge_candidates),
        ("references.bib", _tc.merge_bibtex),
    ):
        merged = merge(_pre_draft_text(run_dir, name), papers)
        (stage_dir / name).write_text(merged, encoding="utf-8")
    return ["candidates.jsonl", "references.bib"]


def _merge_closest_work(stage_dir: Path, run_dir: Path) -> list[str]:
    """Make the papers closest to the hypotheses citable: stage 8 may have found them itself."""
    try:
        papers = _closest_papers(run_dir)
        known = _known_papers(run_dir)
        new: list[Paper] = []
        for paper in papers:
            title = _normalise_title(paper.title)
            if title in known:
                continue
            if paper.cite_key in known.values():
                logger.warning("Stage 16: %r not citable, its key is taken", paper.title)
                continue
            known[title] = paper.cite_key
            new.append(paper)
        return _write_merged(stage_dir, run_dir, new) if new else []
    except Exception:  # noqa: BLE001 - optional; the draft can cite stage 4's papers
        logger.warning("Stage 16: merging the closest work failed", exc_info=True)
        for name in ("candidates.jsonl", "references.bib"):  # no half-written merge
            (stage_dir / name).unlink(missing_ok=True)
        return []


def _resolve_citation_hints(
    llm: LLMClient,
    pm: PromptManager,
    run_dir: Path,
    config: RCConfig,
    plan: _pp.PaperPlan,
) -> tuple[_tc.ResolvedHint, ...]:
    """PR6: look the outline's citation hints up in OpenAlex / Semantic Scholar."""
    hints = [h for s in plan.sections for h in s.citation_hints]
    if not hints:
        return ()

    def propose_titles(batch: Sequence[_pp.CitationHint]) -> list[str | None]:
        from berb.utils.json_parse import parse_llm_json

        items = [h.model_dump(include={"kind", "name", "description", "year_hint"}) for h in batch]
        sp = pm.for_stage("targeted_citation_titles", hints=json.dumps(items, indent=1))
        messages = [
            {"role": "system", "content": sp.system},
            {"role": "user", "content": sp.user},
        ]
        tokens = sp.max_tokens or 2048
        content = ""
        # A reasoning model may spend the whole budget on CoT: retry once with 2x.
        for budget in (tokens, tokens * 2):
            content = llm.chat(
                messages,
                json_mode=True,
                temperature=0.0,
                max_tokens=budget,
                strip_thinking=True,
            ).content
            if content.strip():
                break
        data = parse_llm_json(content, None)
        titles = data.get("titles") if isinstance(data, dict) else None
        if not isinstance(titles, list):
            raise ValueError("reply has no 'titles' list")
        return [t if isinstance(t, str) else None for t in titles]

    def search(title: str) -> list[Paper]:
        # arXiv is left out: OpenAlex indexes it, and each source adds a rate-limit sleep.
        return search_papers(
            title,
            limit=3,
            sources=("openalex", "semantic_scholar"),
            s2_api_key=config.llm.s2_api_key,
        )

    results = _tc.resolve_hints(
        hints,
        propose_titles=propose_titles,
        search=search,
        existing=_known_papers(run_dir),
        max_hints=config.writing.targeted_citations.max_hints,
    )
    logger.info(
        "Stage 16: targeted citations — %d of %d hint(s) resolved, %d already in the bibliography",
        sum(r.outcome == "resolved" for r in results),
        len(results),
        sum(r.outcome == "duplicate" for r in results),
    )
    return results


def _with_cite_keys(plan: _pp.PaperPlan, results: Sequence[_tc.ResolvedHint]) -> _pp.PaperPlan:
    """*plan* with each hint's ``cite_key`` set from *results* (``None`` if unresolved)."""
    keys = {_normalise_title(r.hint.name): r.cite_key for r in results if r.cite_key}
    sections = [
        s.model_copy(
            update={
                "citation_hints": [
                    h.model_copy(update={"cite_key": keys.get(_normalise_title(h.name))})
                    for h in s.citation_hints
                ]
            }
        )
        for s in plan.sections
    ]
    return plan.model_copy(update={"sections": sections})


def _write_targeted(
    stage_dir: Path, run_dir: Path, results: Sequence[_tc.ResolvedHint]
) -> list[str]:
    """Write the resolution log, and the merged bibliography when a hint resolved."""
    if not results:
        return []
    (stage_dir / "targeted_citations.json").write_text(
        json.dumps([r.to_dict() for r in results], indent=2), encoding="utf-8"
    )
    papers = [r.paper for r in results if r.paper is not None]
    if not papers:
        return ["targeted_citations.json"]
    return ["targeted_citations.json", *_write_merged(stage_dir, run_dir, papers)]


def _unmerged_targeted(
    stage_dir: Path, results: Sequence[_tc.ResolvedHint]
) -> tuple[tuple[_tc.ResolvedHint, ...], list[str]]:
    """Recover from a failed merge write: drop the partial pair, keep the log.

    A newly resolved paper never reached the bibliography, so its key is
    cleared (the outline must not name it). A duplicate's key was already
    there and stays.
    """
    for name in ("candidates.jsonl", "references.bib"):  # no half-written merge
        (stage_dir / name).unlink(missing_ok=True)
    kept = tuple(replace(r, cite_key=None) if r.outcome == "resolved" else r for r in results)
    log = stage_dir / "targeted_citations.json"
    try:
        if kept:
            log.write_text(json.dumps([r.to_dict() for r in kept], indent=2), encoding="utf-8")
    except OSError:
        logger.warning("Stage 16: targeted citation log write failed", exc_info=True)
        log.unlink(missing_ok=True)
    return kept, ["targeted_citations.json"] if log.exists() else []


def _load_outline_plan(run_dir: Path) -> _pp.PaperPlan | None:
    """Stage 16's ``outline.json``, or ``None`` when absent or invalid (fail open)."""
    text = _read_prior_artifact(run_dir, "outline.json")
    if not text:
        return None
    try:
        return _pp.PaperPlan.model_validate_json(text)
    except ValueError:  # pydantic.ValidationError subclasses ValueError
        logger.warning("Stage 17: outline.json invalid — using outline.md", exc_info=True)
        return None


def _stage14_figure_inventory(run_dir: Path) -> dict[str, _pp.FigureRef]:
    """Rendered stage-14 figures, newest iteration first (the charts stage 22 copies).

    Prefers the FigureAgent manifest (ids, titles, captions); falls back to the
    chart files themselves, keyed by file stem.
    """
    for s14 in sorted(run_dir.glob("stage-14*"), key=_stage_rank, reverse=True):
        for name in ("figure_plan_final.json", "figure_plan.json"):
            path = s14 / name
            try:
                text = path.read_text(encoding="utf-8") if path.is_file() else ""
            except (OSError, UnicodeDecodeError):  # unreadable plan: skip it, like stage 17 did
                logger.warning("Stage 16/17: cannot read %s", path, exc_info=True)
                text = ""
            data = _safe_json_loads(text, {}) if text else {}
            entries = data.get("manifest") if isinstance(data, dict) else None
            refs = {
                str(e["figure_id"]): _pp.FigureRef(
                    figure_id=str(e["figure_id"]),
                    file=Path(str(e["file_path"])).name,
                    title=str(e.get("title") or ""),
                    caption=str(e.get("caption") or ""),
                    section=str(e.get("paper_section") or e.get("section") or ""),
                )
                for e in (entries if isinstance(entries, list) else [])
                if isinstance(e, dict) and e.get("figure_id") and e.get("file_path")
            }
            if refs:
                return refs
        charts = sorted((s14 / "charts").glob("*.png")) if (s14 / "charts").is_dir() else []
        if charts:
            return {
                p.stem: _pp.FigureRef(p.stem, p.name, p.stem.replace("_", " ").title())
                for p in charts
            }
    return {}


def _structured_outline(
    llm: LLMClient,
    pm: PromptManager,
    run_dir: Path,
    prompt_vars: dict[str, Any],
) -> tuple[_pp.PaperPlan, tuple[Finding, ...]] | None:
    """Ask for a JSON plan; retry once. ``None`` = use the markdown outline.

    An invalid reply is retried with the validation error appended; an empty
    one (a reasoning model spent its budget) with twice the token budget.
    """
    from pydantic import ValidationError

    from berb.prompts import SECTION_WORD_TARGETS
    from berb.utils.json_parse import parse_llm_json

    figures = _stage14_figure_inventory(run_dir)
    figure_list = "\n".join(
        f"- {r.figure_id}: {r.title or r.file} (suggested section: {r.section or 'any'})"
        for r in figures.values()
    )
    sp = pm.for_stage("paper_outline_structured", figures=figure_list or "(none)", **prompt_vars)
    user = sp.user
    max_tokens = sp.max_tokens
    for attempt in (1, 2):
        resp = _chat_with_prompt(llm, sp.system, user, json_mode=True, max_tokens=max_tokens)
        if not resp.content.strip() and max_tokens:
            logger.warning("Stage 16: empty structured outline — retrying with 2x tokens")
            max_tokens *= 2
            continue
        try:
            plan = _pp.PaperPlan.model_validate(parse_llm_json(resp.content, None))
        except ValidationError as exc:
            logger.warning("Stage 16: structured outline attempt %d invalid: %s", attempt, exc)
            user = (
                f"{sp.user}\n\nYour previous reply failed validation:\n{str(exc)[:2000]}\n"
                "Return a corrected JSON object."
            )
            continue
        return _pp.validate_plan(plan, figures, SECTION_WORD_TARGETS)
    logger.warning("Stage 16: structured outline invalid twice — using the markdown outline")
    return None


_SETUP_CODE_CHARS = 48_000


def _reported_version(run_dir: Path) -> tuple[Path | None, str]:
    """The code directory behind the reported result, and what that code printed."""
    best_path = run_dir / "experiment_summary_best.json"
    if not best_path.exists():
        best_path = run_dir / "stage-14" / "experiment_summary.json"
    best = _safe_json_loads(best_path.read_text(encoding="utf-8"), {}) if best_path.exists() else {}
    best_run = best.get("best_run") if isinstance(best, dict) else None
    metrics = best_run.get("metrics") if isinstance(best_run, dict) else None

    # The promoted result is not always experiment_final's: find the version that printed it.
    version: Path | None = None
    output = ""
    for log_path in run_dir.glob("stage-13*/refinement_log.json"):
        log = _safe_json_loads(log_path.read_text(encoding="utf-8"), {})
        for step in log.get("iterations", []) if isinstance(log, dict) else []:
            for box in (step.get("sandbox"), step.get("sandbox_after_fix")):
                if metrics and isinstance(box, dict) and box.get("metrics") == metrics:
                    output = str(box.get("stdout") or "")
                    version = log_path.parent / str(step.get("version_dir", ""))
    # A repair cycle runs its own code and writes no refinement log.
    for path in run_dir.glob("stage-14_repair_v*/experiment_summary.json"):
        box = _safe_json_loads(path.read_text(encoding="utf-8"), {}).get("best_run", {})
        if metrics and box.get("metrics") == metrics:
            version, output = path.parent / "experiment", str(box.get("stdout") or "")
    return version if version and read_sources(version) else None, output


def _collect_experiment_setup(run_dir: Path) -> str:
    """The code and output of the run the paper reports, so it can state the settings used."""
    from berb.pipeline.experiment_repair import _load_experiment_code

    version, output = _reported_version(run_dir)
    code = read_sources(version) if version else {}
    code = code or _load_experiment_code(run_dir)
    if not code:
        return ""

    # Smallest files first: settings live in config and data files, not in the largest ones.
    blocks: list[str] = []
    room = _SETUP_CODE_CHARS
    for name, text in sorted(code.items(), key=lambda item: len(item[1])):
        if room <= 0:
            break
        blocks.append(
            f"### {name}\n```{'julia' if name.endswith('.jl') else 'python'}\n{text[:room]}\n```"
        )
        room -= len(text)
    if len(output) > 3000:
        output = output[:2000] + "\n[...]\n" + output[-1000:]
    return (
        "\n\n## EXPERIMENT SETUP (the code that produced the results, and what it printed)\n"
        "Take the data generator, sizes, model, optimiser, seeds and every other setting from "
        "here and state them in the paper. Report what was executed: where the output differs "
        "from the code (for example fewer training steps), the output is right. Call a setting "
        "undocumented only if neither shows it, and never guess one.\n\n"
        + (f"### Output\n```\n{output}\n```\n\n" if output else "")
        + "\n\n".join(blocks)
        + "\n"
    )


_MAX_RESULT_LINES = 400


def _without_short_copies(lines: list[str]) -> list[str]:
    """*lines* without the copies of a result under a less exact name.

    One printed line `condition=c seed=s m: 1` arrives as `c/s/m`, `c/m`, `m` and the line itself.
    The short names hold only the last value, and the copies push later results over the limit.
    """
    names = {line.strip().rsplit(":", 1)[0].strip() for line in lines}
    short: set[str] = set()
    for name in names:
        parts = name.split("/")
        if len(parts) >= 3:
            short |= {f"{parts[0]}/{parts[-1]}", parts[-1]}
    return [
        line
        for line in lines
        if (name := line.strip().rsplit(":", 1)[0].strip()) not in short
        and not (name.startswith("condition=") and name.split()[-1] in short)
    ]


def _collect_raw_experiment_metrics(run_dir: Path) -> tuple[str, bool]:
    """Collect raw experiment metric lines from stdout for paper writing.

    Returns a tuple of (formatted block, has_parsed_metrics).
    ``has_parsed_metrics`` is True when at least one run had a non-empty
    ``metrics`` dict in its JSON payload — a reliable signal of real data.
    """
    metric_lines: list[str] = []
    run_count = 0
    has_parsed_metrics = False

    for stage_subdir in sorted(run_dir.glob("stage-*/runs")):
        if _is_archived_stage_path(stage_subdir):
            continue
        for run_file in sorted(stage_subdir.glob("*.json")):
            if run_file.name == "results.json":
                continue
            try:
                payload = json.loads(run_file.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(payload, dict):
                continue

            # R10: Skip simulated data — only collect real experiment results
            if payload.get("status") == "simulated":
                continue

            run_count += 1

            # Extract from parsed metrics (check both 'metrics' and 'key_metrics')
            metrics = payload.get("metrics", {}) or payload.get("key_metrics", {})
            if isinstance(metrics, dict) and metrics:
                has_parsed_metrics = True
                for k, v in metrics.items():
                    metric_lines.append(f"  {k}: {v}")

            # Also extract from stdout for full detail
            # BUG-23: Filter out infrastructure lines that are NOT experiment results
            _INFRA_KEYS = {
                "SEED_COUNT",
                "TIME_ESTIMATE",
                "TRAINING_STEPS",
                "REGISTERED_CONDITIONS",
                "METRIC_DEF",
                "GPU_MEMORY",
                "BATCH_SIZE",
                "NUM_WORKERS",
                "TOTAL_PARAMS",
                "time_budget_sec",
                "max_epochs",
                "num_seeds",
            }
            stdout = payload.get("stdout", "")
            crashed = payload.get("status") == "failed" and not payload.get("timed_out")
            if stdout and not crashed:
                for line in stdout.splitlines():
                    line = line.strip()
                    if ":" in line:
                        parts = line.rsplit(":", 1)
                        try:
                            float(parts[1].strip())
                            key_part = parts[0].strip().split("/")[-1]  # last segment
                            if key_part in _INFRA_KEYS:
                                continue  # skip infrastructure lines
                            metric_lines.append(f"  {line}")
                        except (ValueError, TypeError, IndexError):
                            pass

    # R19-4 + R23-1: Collect metrics from refinement_log.json (Stage 13).
    # If refinement has richer data than Stage 12 runs/, REPLACE Stage 12 data
    # to avoid confusing the paper writer with conflicting sources.
    _refine_lines: list[str] = []
    _refine_run_count = 0
    # Scan ALL refinement logs across versions, pick by quality (primary
    # metric) then richness (metric count).  BUG-207: Previous logic picked
    # the sandbox entry with the most metric keys regardless of whether it
    # represented a regression (e.g. sandbox_after_fix with 1.29% accuracy
    # winning over sandbox with 78.93% because it had 6 more keys).
    _best_refine_metrics: dict[str, Any] = {}
    _best_refine_stdout = ""
    _best_refine_primary: float | None = None
    for _rl_path in sorted(run_dir.glob("stage-13*/refinement_log.json")):
        try:
            _rlog = json.loads(_rl_path.read_text(encoding="utf-8"))
            for _it in _rlog.get("iterations", []):
                for _sbx_key in ("sandbox", "sandbox_after_fix"):
                    _sbx = _it.get(_sbx_key, {})
                    if not isinstance(_sbx, dict) or _run_crashed(_sbx):
                        continue
                    _sbx_metrics = _sbx.get("metrics", {})
                    if not isinstance(_sbx_metrics, dict) or not _sbx_metrics:
                        continue
                    # Extract primary metric value for quality comparison
                    _sbx_primary: float | None = None
                    for _pm_key in ("primary_metric", "best_metric"):
                        if _pm_key in _sbx_metrics:
                            try:
                                _sbx_primary = float(_sbx_metrics[_pm_key])
                            except (ValueError, TypeError):
                                pass
                            break
                    # Prefer higher primary metric; fall back to count
                    _dominated = False
                    if _best_refine_primary is not None and _sbx_primary is not None:
                        if _sbx_primary > _best_refine_primary:
                            _dominated = True  # new is better
                        elif _sbx_primary < _best_refine_primary * 0.5:
                            continue  # skip: regression (>50% worse)
                    # Accept if quality-dominant or richer-with-no-regression
                    if _dominated or len(_sbx_metrics) > len(_best_refine_metrics):
                        _best_refine_metrics = _sbx_metrics
                        _best_refine_stdout = _sbx.get("stdout", "")
                        _best_refine_primary = _sbx_primary
        except (json.JSONDecodeError, OSError):
            pass

    if _best_refine_metrics and len(_best_refine_metrics) > len(metric_lines) // 2:
        # Refinement has richer data — REPLACE Stage 12 data to avoid conflicts
        metric_lines = []
        run_count = 1
        for k, v in _best_refine_metrics.items():
            metric_lines.append(f"  {k}: {v}")
        # Also extract PAIRED and metric lines from stdout
        if _best_refine_stdout:
            for _line in _best_refine_stdout.splitlines():
                _line = _line.strip()
                if _line.startswith("PAIRED:"):
                    metric_lines.append(f"  {_line}")
                elif ":" in _line:
                    parts = _line.rsplit(":", 1)
                    try:
                        float(parts[1].strip())
                        metric_lines.append(f"  {_line}")
                    except (ValueError, TypeError, IndexError):
                        pass
    elif _best_refine_metrics:
        # Refinement has some data but not richer — append to existing
        run_count += 1
        for k, v in _best_refine_metrics.items():
            metric_lines.append(f"  {k}: {v}")
        if _best_refine_stdout:
            for _line in _best_refine_stdout.splitlines():
                _line = _line.strip()
                if _line.startswith("PAIRED:"):
                    metric_lines.append(f"  {_line}")

    # The promoted best iteration is what the paper is checked against, so when
    # there is one it is the only source: the scan above always prefers a higher
    # score, which picks the worst version of an error metric.
    best_path = run_dir / "experiment_summary_best.json"
    best = _safe_json_loads(best_path.read_text(encoding="utf-8"), {}) if best_path.exists() else {}
    best_run = best.get("best_run") if isinstance(best, dict) else None
    best_metrics = best_run.get("metrics") if isinstance(best_run, dict) else None
    if isinstance(best_metrics, dict) and best_metrics:
        metric_lines = [f"  {k}: {v}" for k, v in best_metrics.items()]
        run_count = 1
        has_parsed_metrics = True

    if not metric_lines:
        return "", has_parsed_metrics

    # Deduplicate while preserving order
    seen: set[str] = set()
    unique: list[str] = []
    for line in metric_lines:
        if line not in seen:
            seen.add(line)
            unique.append(line)

    unique = _without_short_copies(unique)

    # BUG-29: Reformat raw metric lines into human-readable condition summaries
    # to prevent LLM from pasting raw path-style lines into the paper
    _grouped: dict[str, list[str]] = {}
    _ungrouped: list[str] = []
    for line in unique[:_MAX_RESULT_LINES]:
        stripped = line.strip()
        # Match pattern: condition/env/step/metric: value
        parts = stripped.split("/")
        if len(parts) >= 3 and ":" in parts[-1]:
            cond = parts[0]
            detail = "/".join(parts[1:])
            _grouped.setdefault(cond, []).append(f"  - {detail}")
        else:
            _ungrouped.append(stripped)

    formatted_lines: list[str] = []
    if _grouped:
        for cond, details in sorted(_grouped.items()):
            formatted_lines.append(f"## Condition: {cond}")
            formatted_lines.extend(details[:30])
    if _ungrouped:
        formatted_lines.extend(_ungrouped)

    return (
        f"\n\nACTUAL EXPERIMENT DATA (from {run_count} run(s) — use ONLY these numbers):\n"
        "```\n" + "\n".join(formatted_lines) + "\n```\n"
        "CRITICAL: Every number in the Results table MUST come from the data above. "
        "Do NOT round excessively, do NOT invent numbers, do NOT change values. "
        f"The experiment ran {run_count} time(s), and one run can cover several seeds — "
        "state this accurately in the methodology.\n"
        "NEVER paste raw metric paths (like 'condition/env/step/metric: value') "
        "into the paper. Always convert to formatted LaTeX tables or inline prose.\n"
    ), has_parsed_metrics


def _write_part(llm: LLMClient, system: str, user: str, max_tokens: int) -> str:
    """One of the three drafting calls. Raises when the model cannot complete it.

    Nothing may stand in for a missing part: whatever is returned here is
    reviewed, revised and exported as the paper.
    """
    for budget in (max_tokens, 2 * max_tokens):
        resp = _chat_with_prompt(llm, "", user, max_tokens=budget, retries=2, cached_prefix=system)
        if resp.content.strip() and not resp.truncated:
            return resp.content.strip()
        logger.warning("Stage 17: reply empty or cut at %d tokens", budget)
    raise RuntimeError("Stage 17: the model did not return a complete part of the paper")


_RE_MAIN_HEADING = re.compile(
    rf"^(#{{1,2}})[ \t*\d.]*({'|'.join(n for names in _pp.CALL_SECTIONS for n in names)})"
    r"[ \t*]*(?::.*)?$",
    re.IGNORECASE | re.MULTILINE,
)


def _drop_repeated_sections(parts: Sequence[str]) -> list[str]:
    """Leave out a section that a call wrote although the call asked for it wrote it too."""
    split: list[list[tuple[str, str]]] = []
    for part in parts:
        # Same length, without the code comments that look like headings
        text = re.sub(r"^```.*?^```", lambda m: m[0].replace("#", " "), part, flags=re.M | re.S)
        # A section runs to the next heading of the level this part uses for its main ones
        level = min((len(m[1]) for m in _RE_MAIN_HEADING.finditer(text)), default=2)
        starts = [m.start() for m in re.finditer(rf"^#{{1,{level}}}\s", text, re.M)]
        heads = [None, *(_RE_MAIN_HEADING.match(text, i) for i in starts)]
        chunks = [part[i:j] for i, j in zip([0, *starts], [*starts, None], strict=True)]
        split.append([(m[2].lower() if m else "", c) for m, c in zip(heads, chunks, strict=True)])
    written = [
        {name for name, _ in chunks} & set(own)
        for own, chunks in zip(_pp.CALL_SECTIONS, split, strict=True)
    ]
    return [
        "".join(
            c for name, c in chunks if name in written[i] or not any(name in w for w in written)
        )
        for i, chunks in enumerate(split)
    ]


# What the calls below ask of Method and Experiments, of the first table and of the others.
_METHOD_SECTIONS = (
    "5. **Method** (1000-1500 words): formal problem definition with mathematical notation "
    "($x$, $\\theta$, etc.), detailed algorithm description with equations, step-by-step procedure, "
    "complexity analysis, design rationale for key choices. Include algorithm pseudocode if applicable. "
    "Write as FLOWING PROSE — do NOT use bullet-point lists for method components.\n"
    "6. **Experiments** (800-1200 words): detailed experimental setup, datasets with statistics "
    "(size, splits, features), all baselines and their implementations, hyperparameter settings "
    "in a markdown table, evaluation metrics with mathematical definitions, hardware and runtime info.\n"
    "METHOD NAMES IN TABLES: Use SHORT abbreviations (4-8 chars) for method names "
    "in tables. Define abbreviation mappings in a footnote. "
    "NEVER put method names longer than 20 characters in table cells.\n",
    "   - START with an AGGREGATED results table (Table 1): rows = methods, columns = metrics.\n"
    "     Each cell = mean \u00b1 std across seeds. Bold the best value per column.\n",
    "   - Follow with a PER-REGIME table (Table 2) breaking down by easy/hard regimes.\n"
    "   - Include a STATISTICAL COMPARISON table (Table 3): paired t-tests between key methods.\n",
)
_NUMERICAL_SECTIONS = (
    "5. **Method** (1000-1500 words): the equations of the system, the quantities measured with "
    "their definitions, how the numbers are computed, and why each choice was made. Flowing prose.\n"
    "6. **Experiments** (800-1200 words): the cases and their parameter values in a markdown table, "
    "initial conditions, number of orbits and seeds, maximum time, the known result that was "
    "reproduced, and the rule by which each prediction is supported, refuted or undecided.\n"
    "Describe the cases in words or symbols of the field, never by labels from the program.\n",
    "   - START with the table that decides the main prediction (Table 1): one row for each group "
    "of cases, with the measured value, its uncertainty and the predicted value. No case is best, "
    "so mark none.\n",
    "   - Then one table or figure for each further prediction, and the verdict on each.\n"
    "   - Keep a test that was added after the first results apart, and say so where it appears.\n",
)


def _write_paper_sections(
    *,
    llm: LLMClient,
    pm: PromptManager,
    run_dir: Path | None = None,
    preamble: str,
    topic_constraint: str,
    exp_metrics_instruction: str,
    citation_instruction: str,
    outline: str,
    model_name: str = "",
    related_work_instruction: str = "",
    outline_parts: Sequence[str] | None = None,
    plan_figures: bool = False,
    numerical: bool = False,
) -> str:
    """Write a conference-grade paper in 3 sequential LLM calls.

    Call 1: Title + Abstract + Introduction + Related Work
    Call 2: Method + Experiments (with full experiment data)
    Call 3: Results + Discussion + Limitations + Conclusion

    Each call receives prior sections for coherence. *related_work_instruction*
    (reference digests, ``writing.related_work.grounded``) goes to call 1 only.
    *outline_parts* (``writing.outline.structured``) gives each call its own
    slice of the plan instead of the whole *outline*; with *plan_figures* the
    plan's per-section figure assignments replace the "2 figures in Results"
    rule. *numerical* asks for a journal paper on a numerical study, not an ML one.
    """
    kind = "physics or applied mathematics journal" if numerical else "NeurIPS/ICML-quality"
    title_rule = (
        "It says what was studied or found, without a method name or acronym."
        if numerical
        else "Create a catchy method name first, then build the title: 'MethodName: Subtitle'."
    )
    _setup_and_tables = _NUMERICAL_SECTIONS if numerical else _METHOD_SECTIONS
    out1, out2, out3 = outline_parts or (outline, outline, outline)
    _results_figures = (
        "   - Embed the figures the outline assigns to each section, using markdown image "
        "syntax exactly as given there. Figures MUST be referenced in text: "
        "'As shown in Figure 1, ...'\n"
        if plan_figures
        else "   - MUST include at least 2 figures using markdown image syntax: "
        "![Caption](charts/filename.png)\n"
        "     One figure MUST be a performance comparison chart. Figures MUST be referenced "
        "     in text: 'As shown in Figure 1, ...'\n"
    )
    # Render writing_structure block for injection
    try:
        _writing_structure = pm.block("writing_structure")
    except (KeyError, Exception):  # noqa: BLE001
        _writing_structure = ""

    _overlay = _get_evolution_overlay(run_dir, "paper_draft")
    system = pm.for_stage(
        "paper_draft",
        evolution_overlay=_overlay,
        preamble=preamble,
        topic_constraint=topic_constraint,
        exp_metrics_instruction=exp_metrics_instruction,
        citation_instruction=citation_instruction,
        writing_structure=_writing_structure,
        outline=outline,
    ).system

    sections: list[str] = []

    # --- R4-3: Title guidelines and abstract structure ---
    try:
        title_guidelines = pm.block("title_guidelines")
    except (KeyError, Exception):  # noqa: BLE001
        title_guidelines = ""
    try:
        abstract_structure = pm.block("abstract_structure")
    except (KeyError, Exception):  # noqa: BLE001
        abstract_structure = ""

    # IMP-20/25/31/24: Academic style, narrative, anti-hedging, anti-repetition
    try:
        academic_style_guide = pm.block("academic_style_guide")
    except (KeyError, Exception):  # noqa: BLE001
        academic_style_guide = ""
    try:
        narrative_writing_rules = pm.block("narrative_writing_rules")
    except (KeyError, Exception):  # noqa: BLE001
        narrative_writing_rules = ""
    try:
        anti_hedging_rules = pm.block("anti_hedging_rules")
    except (KeyError, Exception):  # noqa: BLE001
        anti_hedging_rules = ""
    try:
        anti_repetition_rules = pm.block("anti_repetition_rules")
    except (KeyError, Exception):  # noqa: BLE001
        anti_repetition_rules = ""

    # These four blocks were previously re-embedded verbatim in each of the
    # 3 call*_user strings below (identical bytes every time). Folded into
    # `system` instead — `system` is already byte-identical across all 3
    # calls in this function, so it becomes the cached_prefix passed to
    # _chat_with_prompt, letting the provider cache this ~2-3k token static
    # payload once instead of paying full price on every call.
    system = (
        f"{system}\n\n"
        f"{academic_style_guide}\n"
        f"{narrative_writing_rules}\n"
        f"{anti_hedging_rules}\n"
        f"{anti_repetition_rules}"
    )

    # Cross-run writing style patterns (transitions, hedging phrases) mined
    # from this run's own literature corpus abstracts and persisted across
    # runs in .berb_cache/writing_patterns.json. Regex-based extraction only
    # (no LLM provider passed in) — cheap, deterministic, non-blocking.
    _style_patterns_block = ""
    if run_dir is not None:
        try:
            import asyncio

            from berb.writing.pattern_memory import (
                WritingPatternMemoryConfig,
                WritingPatternMiner,
                WritingPatternRetriever,
            )

            _candidates_text = _read_prior_artifact(run_dir, "candidates.jsonl") or ""
            _papers_for_mining = []
            for _line in _candidates_text.strip().splitlines():
                _row = _safe_json_loads(_line, {})
                if isinstance(_row, dict) and _row.get("abstract"):
                    _papers_for_mining.append(
                        {"id": _row.get("cite_key", ""), "text": _row["abstract"]}
                    )
            if _papers_for_mining:
                _pm_config = WritingPatternMemoryConfig(
                    persistence_path=str(Path(".berb_cache") / "writing_patterns.json"),
                    auto_save=True,
                )
                _miner = WritingPatternMiner(llm_provider=None, config=_pm_config)
                _mined_memory = asyncio.run(
                    _miner.mine_from_papers(_papers_for_mining[:30], domain="")
                )
                _retriever = WritingPatternRetriever(_mined_memory)
                _style_patterns_block = _retriever.get_patterns_as_prompt_context()
        except Exception:  # noqa: BLE001
            pass

    # Quantitative style fingerprint (sentence length, hedging/passive-voice
    # ratio, vocabulary level) computed directly from this run's own
    # literature abstracts — bypasses style_fingerprint.py's author-search
    # path, which needs Semantic Scholar/OpenAlex client wrappers Berb
    # doesn't currently expose in the shape it expects. The statistical
    # extraction itself is pure regex and works fine on any text sample.
    _style_fingerprint_block = ""
    if run_dir is not None:
        try:
            import asyncio as _asyncio_sf

            from berb.writing.style_fingerprint import (
                AuthorProfile,
                StyleFingerprintEngine,
            )

            _candidates_text_sf = _read_prior_artifact(run_dir, "candidates.jsonl") or ""
            _abstracts: dict[str, str] = {}
            for _line_sf in _candidates_text_sf.strip().splitlines():
                _row_sf = _safe_json_loads(_line_sf, {})
                if (
                    isinstance(_row_sf, dict)
                    and _row_sf.get("abstract")
                    and _row_sf.get("cite_key")
                ):
                    _abstracts[_row_sf["cite_key"]] = _row_sf["abstract"]
            if len(_abstracts) >= 3:
                _sf_engine = StyleFingerprintEngine()
                _corpus_profile = AuthorProfile(
                    name="Literature corpus", top_papers=list(_abstracts)
                )
                _fingerprint = _asyncio_sf.run(
                    _sf_engine.extract_style_from_authors([_corpus_profile], paper_texts=_abstracts)
                )
                _style_fingerprint_block = _fingerprint.to_prompt_context()
        except Exception:  # noqa: BLE001
            pass

    # --- Call 1: Title + Abstract + Introduction + Related Work ---
    call1_user = (
        f"{preamble}\n\n"
        f"{topic_constraint}"
        f"{citation_instruction}"
        f"{related_work_instruction}\n\n"
        f"{_style_patterns_block}\n\n"
        f"{_style_fingerprint_block}\n\n"
        f"{title_guidelines}\n\n"
        f"Write the following sections of a {kind} paper in markdown. "
        "Follow the LENGTH REQUIREMENTS strictly:\n\n"
        f"1. **Title** (HARD RULE: MUST be 14 words or fewer. {title_rule} "
        "If your title exceeds 14 words, "
        "it will be automatically rejected. NEVER use 'Untitled Paper'.)\n"
        f"2. **Abstract** (150-220 words — HARD LIMIT. Do NOT exceed 220 words. "
        f"Do NOT include raw metric paths or 16-digit decimals.){abstract_structure}\n"
        "3. **Introduction** (800-1000 words): real-world motivation, problem statement, "
        "research gap analysis with citations, method overview, 3-4 contributions as bullet points, "
        "paper organization paragraph. MUST cite 8-12 references.\n"
        "4. **Related Work** (600-800 words): organized into 3-4 thematic subsections, each discussing "
        "4-5 papers with proper citations. Compare approaches, identify limitations, position this work.\n\n"
        f"Outline:\n{out1}\n\n"
        "Output markdown with ## headers. Do NOT include a References section.\n"
        "IMPORTANT: Start DIRECTLY with '## Title'. Do NOT include any preamble, "
        "data verification, condition listing, or metric enumeration before the title. "
        "The paper should read like a published manuscript, not a data report."
    )
    # R14-1: Higher token limit for reasoning models
    _paper_max_tokens = 12000
    if any(model_name.startswith(p) for p in ("gpt-5", "o3", "o4")):
        _paper_max_tokens = 24000

    part1 = _write_part(llm, system, call1_user, _paper_max_tokens)
    sections.append(part1)
    logger.info("Stage 17: Part 1 (Title+Abstract+Intro+Related Work) — %d chars", len(part1))

    # --- Call 2: Method + Experiments ---
    call2_user = (
        f"{preamble}\n\n"
        f"{topic_constraint}"
        f"{exp_metrics_instruction}\n\n"
        # IMP-21: Citation instruction for Method + Experiments
        "CITATION REQUIREMENT: The Method section MUST cite at least 3-5 related "
        "technical papers (foundations your method builds on). The Experiments section "
        f"{'should cite the source of the known result' if numerical else 'MUST cite baseline method papers'}"
        ". Use [cite_key] syntax.\n"
        f"{citation_instruction}\n\n"
        "You are continuing a paper. The sections written so far are:\n\n"
        f"---\n{part1}\n---\n\n"
        "Now write the next sections, maintaining consistency with the above:\n\n"
        f"{_setup_and_tables[0]}\n"
        f"Outline:\n{out2}\n\n"
        "Output markdown with ## headers. Continue from where Part 1 ended."
    )
    part2 = _write_part(llm, system, call2_user, _paper_max_tokens)
    sections.append(part2)
    logger.info("Stage 17: Part 2 (Method+Experiments) — %d chars", len(part2))

    # --- Call 3: Results + Discussion + Limitations + Conclusion ---
    call3_user = (
        f"{preamble}\n\n"
        f"{topic_constraint}"
        f"{exp_metrics_instruction}\n\n"
        # IMP-21: Citation instruction for Results + Discussion + Conclusion
        "CITATION REQUIREMENT: The Discussion section MUST cite at least 3-5 papers "
        "when comparing findings with prior work. The Conclusion may cite 1-2 "
        "foundational references.\n"
        f"{citation_instruction}\n\n"
        "You are completing a paper. The sections written so far are:\n\n"
        f"---\n{part1}\n\n{part2}\n---\n\n"
        "Now write the final sections, maintaining consistency:\n\n"
        "7. **Results** (600-800 words):\n"
        f"{_setup_and_tables[1]}"
        "     EVERY table MUST have a descriptive caption that allows understanding without "
        "     reading the main text. NEVER use just 'Table 1' as a caption.\n"
        f"{_setup_and_tables[2]}"
        "   - NEVER dump raw per-seed numbers in the main text. Aggregate first, then discuss.\n"
        f"{_results_figures}"
        "8. **Discussion** (400-600 words): interpretation of key findings, unexpected results, "
        "comparison with prior work (CITE 3-5 papers here!), practical implications.\n"
        "9. **Limitations** (200-300 words): honest assessment of scope, dataset, methodology. "
        "ALL caveats consolidated HERE — nowhere else in the paper.\n"
        "10. **Conclusion** (100-200 words MAXIMUM — this is a HARD LIMIT): "
        "Summarize contributions in 2-3 sentences. State main finding in 1 sentence. "
        "Suggest 2-3 concrete future directions in 1-2 sentences. "
        "Do NOT repeat any specific numbers from Results. Do NOT restate the abstract. "
        "A good conclusion is SHORT and forward-looking.\n\n"
        f"Outline:\n{out3}\n\n"
        "CRITICAL FORMATTING RULES FOR ALL SECTIONS:\n"
        "- Write as FLOWING PROSE paragraphs, NOT bullet-point lists\n"
        "- NEVER dump raw metric paths like 'config/method_name/seed_3/primary_metric'\n"
        "- All numbers must be rounded to 4 decimal places maximum\n"
        "- Every table MUST have a descriptive caption (not just 'Table 1')\n"
        "- Use \\begin{algorithm} or pseudocode notation, NOT \\begin{verbatim}\n\n"
        "Output markdown with ## headers. Do NOT include a References section."
    )
    part3 = _write_part(llm, system, call3_user, _paper_max_tokens)
    sections.append(part3)
    logger.info(
        "Stage 17: Part 3 (Results+Discussion+Limitations+Conclusion) — %d chars",
        len(part3),
    )

    # Combine all sections
    draft = "\n\n".join(_drop_repeated_sections(sections))

    # R32: Strip data verification preamble that LLMs sometimes emit before
    # the actual paper.  The preamble typically starts with "## Tested Conditions"
    # or similar headings and ends before "## Title".
    import re as _re_strip

    _title_match = _re_strip.search(r"^## Title\b", draft, _re_strip.MULTILINE)
    if _title_match and _title_match.start() > 200:
        _stripped = draft[_title_match.start() :]
        logger.info(
            "R32: Stripped %d-char preamble before '## Title'",
            _title_match.start(),
        )
        draft = _stripped

    total_words = len(draft.split())
    logger.info("Stage 17: Full draft — %d chars, ~%d words", len(draft), total_words)

    return draft


# ---------------------------------------------------------------------------
# Draft quality validation (section balance + bullet-point density)
# ---------------------------------------------------------------------------

# Sections where bullets/numbered lists are acceptable.
_BULLET_LENIENT_SECTIONS = frozenset(
    {
        "introduction",
        "limitations",
        "limitation",
        "limitations and future work",
        "abstract",
    }
)

# Main body sections used for balance ratio check.
_BALANCE_SECTIONS = frozenset(
    {
        "introduction",
        "related work",
        "method",
        "experiments",
        "results",
        "discussion",
    }
)


def _validate_draft_quality(
    draft: str,
    stage_dir: Path | None = None,
    extra_directives: Sequence[str] = (),
    word_targets: Mapping[str, tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Validate a paper draft for section balance and prose quality.

    Checks:
    1. Per-section word count vs ``SECTION_WORD_TARGETS``.
    2. Bullet-point / numbered-list density per section.
    3. Largest-to-smallest main-section word-count ratio.

    *word_targets* (canonical heading -> range, from a structured outline)
    override ``SECTION_WORD_TARGETS`` for those sections.

    *extra_directives* (e.g. citation coverage) are appended to
    ``revision_directives`` and listed in ``overall_warnings``.

    Returns a dict with ``section_analysis``, ``overall_warnings``, and
    ``revision_directives``.  Optionally writes ``draft_quality.json`` to
    *stage_dir*.
    """
    from berb.prompts import _SECTION_TARGET_ALIASES, SECTION_WORD_TARGETS

    targets = {**SECTION_WORD_TARGETS, **(word_targets or {})}
    _heading_re = re.compile(r"^(#{1,4})\s+(.+)$", re.MULTILINE)
    matches = list(_heading_re.finditer(draft))

    sections_data: list[dict[str, Any]] = []
    for i, m in enumerate(matches):
        level = len(m.group(1))
        heading = m.group(2).strip()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(draft)
        body = draft[start:end].strip()
        sections_data.append(
            {
                "heading": heading,
                "heading_lower": heading.strip().lower(),
                "level": level,
                "body": body,
            }
        )

    section_analysis: list[dict[str, Any]] = []
    overall_warnings: list[str] = []
    revision_directives: list[str] = []
    main_section_words: dict[str, int] = {}

    _bullet_re = re.compile(r"^\s*[-*]\s+", re.MULTILINE)
    _numbered_re = re.compile(r"^\s*\d+\.\s+", re.MULTILINE)

    # BUG-24: Accumulate subsection (H3+) word counts into parent H2 sections
    _subsection_words: dict[str, int] = {}
    _current_parent = ""
    for sec in sections_data:
        if sec["level"] <= 2:
            _current_parent = sec["heading_lower"]
            _subsection_words.setdefault(_current_parent, 0)
        else:
            # Add subsection words to parent
            _subsection_words[_current_parent] = _subsection_words.get(_current_parent, 0) + len(
                sec["body"].split()
            )

    for sec in sections_data:
        if sec["level"] > 2:
            continue
        heading_lower: str = sec["heading_lower"]
        body: str = sec["body"]
        # BUG-24: Include subsection words in the parent's word count
        word_count = len(body.split()) + _subsection_words.get(heading_lower, 0)
        canon = heading_lower
        if canon not in targets:
            canon = _SECTION_TARGET_ALIASES.get(heading_lower, "")
        entry: dict[str, Any] = {
            "heading": sec["heading"],
            "word_count": word_count,
            "canonical": canon,
        }
        if canon and canon in targets:
            lo, hi = targets[canon]
            entry["target"] = [lo, hi]
            if word_count < int(lo * 0.7):
                overall_warnings.append(
                    f"{sec['heading']} is severely under target "
                    f"({word_count} words, target {lo}-{hi})"
                )
                revision_directives.append(
                    f"EXPAND {sec['heading']} from {word_count} to {lo}+ words. "
                    f"Add substantive content \u2014 do NOT pad with filler."
                )
                entry["status"] = "severely_short"
            elif word_count < lo:
                overall_warnings.append(
                    f"{sec['heading']} is under target ({word_count} words, target {lo}-{hi})"
                )
                revision_directives.append(
                    f"Expand {sec['heading']} from {word_count} to {lo}+ words."
                )
                entry["status"] = "short"
            elif word_count > int(hi * 1.3):
                overall_warnings.append(
                    f"{sec['heading']} exceeds target ({word_count} words, target {lo}-{hi})"
                )
                revision_directives.append(
                    f"Compress {sec['heading']} from {word_count} to {hi} words or fewer."
                )
                entry["status"] = "long"
            else:
                entry["status"] = "ok"
        if body:
            total_lines = len([ln for ln in body.splitlines() if ln.strip()])
            bullet_lines = len(_bullet_re.findall(body)) + len(_numbered_re.findall(body))
            density = bullet_lines / total_lines if total_lines > 0 else 0.0
            entry["bullet_density"] = round(density, 2)
            threshold = 0.50 if heading_lower in _BULLET_LENIENT_SECTIONS else 0.25
            if density > threshold and total_lines >= 4:
                overall_warnings.append(
                    f"{sec['heading']} has {bullet_lines}/{total_lines} "
                    f"bullet/numbered lines ({density:.0%} density, "
                    f"threshold {threshold:.0%})"
                )
                revision_directives.append(
                    f"REWRITE {sec['heading']} as flowing academic prose. "
                    f"Convert bullet points to narrative paragraphs."
                )
                entry["bullet_status"] = "high"
            else:
                entry["bullet_status"] = "ok"
        canon_balance = canon or heading_lower
        if canon_balance in _BALANCE_SECTIONS:
            main_section_words[canon_balance] = word_count
        section_analysis.append(entry)

    if len(main_section_words) >= 2:
        wc_values = list(main_section_words.values())
        max_wc = max(wc_values)
        min_wc = min(wc_values)
        if min_wc > 0 and max_wc / min_wc > 3.0:
            largest = max(main_section_words, key=main_section_words.get)  # type: ignore[arg-type]
            smallest = min(main_section_words, key=main_section_words.get)  # type: ignore[arg-type]
            overall_warnings.append(
                f"Section imbalance: {largest} ({max_wc} words) vs "
                f"{smallest} ({min_wc} words) \u2014 ratio {max_wc / min_wc:.1f}x"
            )
            revision_directives.append(
                f"Rebalance sections: expand {smallest} and/or compress {largest} "
                f"to achieve more even section lengths."
            )

    # --- C-4/C-5: Citation count and recency checks ---
    cited_keys = bracket_cite_keys(draft)
    if cited_keys:
        n_citations = len(cited_keys)
        if n_citations < 15:
            overall_warnings.append(
                f"Only {n_citations} unique citations found (target: >=15 for a full paper)"
            )
            revision_directives.append(
                f"Add more references — a top-venue paper typically cites 25-40 works. "
                f"Currently only {n_citations} unique citations."
            )
        # Check recency: count citations with year >= current_year - 2
        _year_pat = re.compile(r"(\d{4})")
        import datetime as _dt_cit

        _cur_year = _dt_cit.datetime.now().year
        recent_count = sum(
            1
            for k in cited_keys
            for m in [_year_pat.search(k)]
            if m and int(m.group(1)) >= _cur_year - 2
        )
        recency_ratio = recent_count / n_citations if n_citations > 0 else 0.0
        if recency_ratio < 0.3 and n_citations >= 10:
            overall_warnings.append(
                f"Citation recency low: only {recent_count}/{n_citations} "
                f"({recency_ratio:.0%}) from last 3 years (target: >=30%%)"
            )

    # --- Abstract and Conclusion length enforcement ---
    for sec in sections_data:
        hl = sec["heading_lower"]
        body_text: str = sec["body"]
        wc = len(body_text.split())
        if hl == "abstract" and wc > 250:
            overall_warnings.append(f"Abstract is too long: {wc} words (target: 150-220 words)")
            revision_directives.append(
                f"COMPRESS the Abstract from {wc} to 150-220 words. "
                f"Remove raw metric values, redundant context, and self-references."
            )
        if hl in ("conclusion", "conclusions", "conclusion and future work"):
            if wc > 300:
                overall_warnings.append(
                    f"Conclusion is too long: {wc} words (target: 100-200 words)"
                )
                revision_directives.append(
                    f"COMPRESS the Conclusion from {wc} to 100-200 words. "
                    f"Do NOT repeat specific metric values from Results. "
                    f"Summarize findings in 2-3 sentences, then 2-3 future directions."
                )

    # --- Raw metric path detection (log dumps in prose) ---
    _raw_path_re = re.compile(
        r"\\texttt\{[a-zA-Z0-9_/.-]+(?:/[a-zA-Z0-9_/.-]+){2,}",
    )
    raw_path_count = len(_raw_path_re.findall(draft))
    if raw_path_count > 3:
        overall_warnings.append(
            f"Raw metric paths in prose: {raw_path_count} instances of "
            f"\\texttt{{config/path/metric}} style dumps"
        )
        revision_directives.append(
            "REMOVE raw experiment log paths from prose. Replace "
            "\\texttt{config/metric/path} with human-readable metric names "
            "and summarize values in tables, not inline text."
        )

    # --- AI-writing-slop detection ---
    # Delegated entirely to AntiAIEncoder (berb/writing/anti_ai.py), the single
    # source of truth for AI-phrase and mechanical/density-based detection.
    # This used to be two separate inline implementations here; consolidated
    # to avoid two uncoordinated, partially-overlapping phrase lists.
    _anti_ai_encoder = AntiAIEncoder(sensitivity=0.7)
    _anti_ai_result = _anti_ai_encoder.detect(draft)
    if _anti_ai_result.recommendations:
        overall_warnings.append(
            f"AI-writing-slop detected: {len(_anti_ai_result.phrases)} flagged phrase(s) "
            f"(ai_score={_anti_ai_result.ai_score:.2f})"
        )
        revision_directives.extend(_anti_ai_result.recommendations)
    _mechanical_warnings = _anti_ai_encoder.detect_mechanical(draft)
    overall_warnings.extend(_mechanical_warnings)
    revision_directives.extend(_mechanical_warnings)

    # --- Academic prose polish (word choice, formality, grammar, hedging) ---
    try:
        import asyncio

        from berb.writing.academic_polisher import AcademicProsePolisher

        _polisher = AcademicProsePolisher()
        _polish_report = asyncio.run(_polisher.polish(draft))
        _actionable = [
            s for s in _polish_report.suggestions if s.severity.value in ("error", "warning")
        ]
        if len(_actionable) > 10:
            _cat_counts: dict[str, int] = {}
            for s in _actionable:
                _cat_counts[s.category.value] = _cat_counts.get(s.category.value, 0) + 1
            _top_cats = sorted(_cat_counts.items(), key=lambda kv: -kv[1])[:3]
            overall_warnings.append(
                f"Academic prose polish: {len(_actionable)} word-choice/grammar/formality "
                f"issue(s) found ({', '.join(f'{n} {c}' for c, n in _top_cats)})"
            )
            revision_directives.append(
                "Fix academic prose issues: replace informal word choices ('utilize'->'use', "
                "'a lot of'->'many'), correct grammar ('data is'->'data are'), and tone down "
                "sentence-initial informal transitions ('But'->'However', 'So'->'Therefore')."
            )
    except Exception:  # noqa: BLE001
        pass

    # --- Related work depth check ---
    _rw_headings = {"related work", "related works", "background", "literature review"}
    rw_body = ""
    for sec in sections_data:
        if sec["heading_lower"] in _rw_headings and sec["level"] <= 2:
            rw_body = sec["body"]
            break
    if rw_body and len(rw_body.split()) > 50:
        _comparative_pats = re.compile(
            r"\b(unlike|in contrast|whereas|while .+ focus|"
            r"however|differ(?:s|ent)|our (?:method|approach) .+ instead|"
            r"we (?:instead|differ)|compared to|as opposed to|"
            r"goes beyond|extends|improves upon|addresses the limitation)\b",
            re.IGNORECASE,
        )
        sentences = [s.strip() for s in re.split(r"[.!?]+", rw_body) if s.strip()]
        comparative_sents = sum(1 for s in sentences if _comparative_pats.search(s))
        ratio = comparative_sents / len(sentences) if sentences else 0.0
        if ratio < 0.15 and len(sentences) >= 5:
            overall_warnings.append(
                f"Related Work is purely descriptive: only {comparative_sents}/{len(sentences)} "
                f"sentences ({ratio:.0%}) contain comparative language (target: >=15%)"
            )
            revision_directives.append(
                "REWRITE Related Work to critically compare with prior methods. "
                "Use phrases like 'unlike X, our approach...', 'in contrast to...', "
                "'while X focuses on... we address...' for at least 20% of sentences."
            )

    # --- Statistical rigor check (result sections) ---
    _results_headings = {"results", "experiments", "experimental results", "evaluation"}
    results_body = ""
    for sec in sections_data:
        if sec["heading_lower"] in _results_headings and sec["level"] <= 2:
            results_body += sec["body"] + "\n"
    if results_body and len(results_body.split()) > 100:
        has_std = bool(
            re.search(
                r"\u00b1|\\pm|\bstd\b|\\std\b|standard deviation",
                results_body,
                re.IGNORECASE,
            )
        )
        has_ci = bool(
            re.search(
                r"confidence interval|\bCI\b|95%|p-value|p\s*<",
                results_body,
                re.IGNORECASE,
            )
        )
        has_seeds = bool(
            re.search(
                r"(?:seed|run|trial)s?\s*[:=]\s*\d|averaged?\s+over\s+\d+\s+(?:seed|run|trial)",
                results_body,
                re.IGNORECASE,
            )
        )
        if not has_std and not has_ci and not has_seeds:
            overall_warnings.append(
                "No statistical measures found in results (no std, CI, p-values, or multi-seed reporting)"
            )
            revision_directives.append(
                "ADD error bars (\u00b1std), confidence intervals, or note the number of "
                "random seeds used. Single-run results without variance reporting "
                "are insufficient for top venues."
            )

    overall_warnings.extend(extra_directives)
    revision_directives.extend(extra_directives)

    result: dict[str, Any] = {
        "section_analysis": section_analysis,
        "overall_warnings": overall_warnings,
        "revision_directives": revision_directives,
    }
    if stage_dir is not None:
        (stage_dir / "draft_quality.json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        if overall_warnings:
            logger.warning(
                "Draft quality: %d warning(s) \u2014 %s",
                len(overall_warnings),
                "; ".join(overall_warnings[:3]),
            )
        else:
            logger.info("Draft quality: all checks passed")
    return result


def _review_compiled_pdf(
    pdf_path: Path,
    llm: LLMClient,
    topic: str,
) -> dict[str, Any]:
    """Multi-dimensional LLM review of compiled paper (AI-Scientist style).

    Scores the paper on 7 academic review dimensions (1-10 each),
    identifies specific strengths/weaknesses, and provides an overall
    accept/reject recommendation with confidence.

    Returns a dict with dimensional scores, issues, and decision.
    """
    if not pdf_path.exists():
        return {}

    # Use source-based review since not all models support vision
    tex_path = pdf_path.with_suffix(".tex")
    if not tex_path.exists():
        return {}

    tex_content = tex_path.read_text(encoding="utf-8")[:12000]

    _, field, venues = _detect_domain(topic)
    review_prompt = (
        f"You are a senior editor or Area Chair in {field}, for venues such as {venues}, "
        "reviewing a paper submission. Provide a rigorous, structured review.\n\n"
        f"PAPER TOPIC: {topic}\n\n"
        f"LaTeX source:\n```latex\n{tex_content}\n```\n\n"
        "REVIEW INSTRUCTIONS:\n"
        "Score each dimension 1-10 (1=unacceptable, 5=borderline, 8=strong accept, "
        "10=best paper candidate). Be critical but fair.\n\n"
        "DIMENSIONS:\n"
        "1. SOUNDNESS: Are claims well-supported? Is methodology correct? "
        "Are there logical gaps or unsupported claims?\n"
        "2. PRESENTATION: Is the writing clear, flowing, and professional? "
        "Are there grammar errors, bullet lists in prose sections, or "
        "boilerplate phrases? Is it free of AI-generated slop?\n"
        "3. CONTRIBUTION: Is the contribution significant? Does it advance "
        "the field beyond incremental improvement?\n"
        "4. ORIGINALITY: Is the approach novel? Does it differentiate clearly "
        "from prior work?\n"
        "5. CLARITY: Are the method and results easy to understand? Are figures "
        "and tables well-designed with descriptive captions?\n"
        "6. SIGNIFICANCE: Would the community benefit from this work? Does it "
        "open new research directions?\n"
        "7. REPRODUCIBILITY: Are experimental details sufficient to reproduce "
        "results? Are hyperparameters, datasets, and metrics clearly stated?\n\n"
        "Also evaluate:\n"
        "- Are all figures referenced in the text?\n"
        "- Are tables properly formatted (booktabs style, no vertical rules)?\n"
        "- Does the related work critically compare, not just list papers?\n"
        "- Are statistical measures (std, CI, multiple seeds) reported?\n"
        "- Is there a clear limitations section?\n\n"
        "Return a JSON object:\n"
        "{\n"
        '  "soundness": N,\n'
        '  "presentation": N,\n'
        '  "contribution": N,\n'
        '  "originality": N,\n'
        '  "clarity": N,\n'
        '  "significance": N,\n'
        '  "reproducibility": N,\n'
        '  "overall_score": N,\n'
        '  "confidence": N,\n'
        '  "decision": "accept" or "reject",\n'
        '  "strengths": ["strength1", "strength2", ...],\n'
        '  "weaknesses": ["weakness1", "weakness2", ...],\n'
        '  "critical_issues": ["issue requiring revision", ...],\n'
        '  "minor_issues": ["formatting/typo issues", ...],\n'
        '  "summary": "2-3 sentence overall assessment"\n'
        "}\n"
    )

    try:
        resp = llm.chat(
            messages=[{"role": "user", "content": review_prompt}],
            system=(
                "You are a meticulous, critical academic reviewer. "
                "You have reviewed 100+ papers at top venues. "
                "Score honestly — most papers deserve 4-6, not 7-9. "
                "Flag any sign of AI-generated boilerplate."
            ),
        )
        review_data = _safe_json_loads(resp.content, {})
        if isinstance(review_data, dict) and "overall_score" in review_data:
            # Compute weighted aggregate if individual scores present
            dim_scores = {
                k: review_data.get(k, 0)
                for k in (
                    "soundness",
                    "presentation",
                    "contribution",
                    "originality",
                    "clarity",
                    "significance",
                    "reproducibility",
                )
            }
            valid = {k: v for k, v in dim_scores.items() if isinstance(v, (int, float)) and v > 0}
            if valid:
                review_data["mean_score"] = round(sum(valid.values()) / len(valid), 2)
            return review_data
    except Exception as exc:  # noqa: BLE001
        logger.debug("PDF review LLM call failed: %s", exc)

    return {}


def _check_ablation_effectiveness(
    exp_summary: dict[str, Any],
    threshold: float = 0.02,
) -> list[str]:
    """P7: Check if ablation results are within *threshold* of baseline.

    Returns a list of warning strings for ineffective ablations.
    Threshold tightened from 5% to 2% (Improvement C) — ablations with
    < 2% relative difference AND < 1pp absolute difference are flagged
    as TRIVIAL.
    """
    warnings: list[str] = []
    cond_summaries = exp_summary.get("condition_summaries", {})
    if not isinstance(cond_summaries, dict) or not cond_summaries:
        return warnings

    # Find baseline/control condition
    baseline_name = None
    baseline_mean = None
    for name, data in cond_summaries.items():
        if not isinstance(data, dict):
            continue
        name_lower = name.lower()
        if any(tag in name_lower for tag in ("baseline", "control", "vanilla", "standard")):
            metrics = data.get("metrics") or {}
            if not isinstance(metrics, dict):
                metrics = {}
            # Use the first metric that has a _mean suffix or the first available
            for mk, mv in metrics.items():
                if mk.endswith("_mean"):
                    baseline_name = name
                    baseline_mean = float(mv)
                    break
            if baseline_mean is None:
                for _mk, mv in metrics.items():
                    try:
                        baseline_name = name
                        baseline_mean = float(mv)
                        break
                    except (TypeError, ValueError):
                        continue
            if baseline_name:
                break

    if baseline_name is None or baseline_mean is None:
        return warnings

    # Check each ablation condition
    checked = 0
    for name, data in cond_summaries.items():
        if not isinstance(data, dict):
            continue
        name_lower = name.lower()
        if name == baseline_name:
            continue
        if not any(tag in name_lower for tag in ("ablation", "no_", "without", "reduced")):
            continue
        metrics = data.get("metrics") or {}
        if not isinstance(metrics, dict):
            metrics = {}
        for mk, mv in metrics.items():
            if not mk.endswith("_mean"):
                continue
            try:
                abl_val = float(mv)
            except (TypeError, ValueError):
                continue
            checked += 1
            if baseline_mean != 0:
                rel_diff = abs(abl_val - baseline_mean) / abs(baseline_mean)
            else:
                rel_diff = abs(abl_val - baseline_mean)
            abs_diff = abs(abl_val - baseline_mean)
            # Improvement C: Tighter check — both relative < threshold
            # AND absolute < 1pp → TRIVIAL
            if rel_diff < threshold and abs_diff < 1.0:
                warnings.append(
                    f"TRIVIAL: Ablation '{name}' {mk}={abl_val:.4f} is within "
                    f"{rel_diff:.1%} (abs {abs_diff:.4f}pp) of baseline "
                    f"'{baseline_name}' {mk}={baseline_mean:.4f} — "
                    f"ablation is ineffective"
                )
            elif rel_diff < threshold:
                warnings.append(
                    f"Ablation '{name}' {mk}={abl_val:.4f} is within "
                    f"{rel_diff:.1%} of baseline '{baseline_name}' "
                    f"{mk}={baseline_mean:.4f} — ablation may be ineffective"
                )
            break  # Only check the first _mean metric per condition

    # Improvement C: Prepend CRITICAL summary if >50% trivial
    trivial_count = sum(1 for w in warnings if w.startswith("TRIVIAL:"))
    if trivial_count > checked / 2:
        warnings.insert(
            0,
            (
                f"CRITICAL: {trivial_count}/{checked} ablations are trivially "
                f"similar to baseline (<{threshold:.0%} relative, <1pp absolute). "
                f"The ablation design is likely broken — components are not effectively removed."
            ),
        )

    return warnings


def _detect_result_contradictions(
    exp_summary: dict[str, Any],
    metric_direction: str = "maximize",
) -> list[str]:
    """P10: Detect contradictions in experiment results before paper writing.

    Returns a list of advisory strings to inject into paper writing prompt.
    """
    advisories: list[str] = []
    cond_summaries = exp_summary.get("condition_summaries", {})
    if not isinstance(cond_summaries, dict) or not cond_summaries:
        return advisories

    # Collect primary metric means per condition
    means: dict[str, float] = {}
    for name, data in cond_summaries.items():
        if not isinstance(data, dict):
            continue
        metrics = data.get("metrics", {})
        primary = f"{exp_summary.get('metric_key')}_mean"
        for mk, mv in metrics.items():
            if mk == primary or (primary not in metrics and mk.endswith("_mean")):
                try:
                    means[name] = float(mv)
                except (TypeError, ValueError):
                    pass
                break

    if len(means) < 2:
        return advisories

    # Check 1: All methods within noise margin (2% relative spread)
    vals = list(means.values())
    val_range = max(vals) - min(vals)
    val_mean = sum(vals) / len(vals)
    if val_mean != 0 and (val_range / abs(val_mean)) < 0.02:
        advisories.append(
            "NULL RESULT: All methods produce nearly identical primary metric values "
            f"(range={val_range:.4f}, mean={val_mean:.4f}). Frame this as a null result — "
            "the methods are statistically indistinguishable. Do NOT claim any method "
            "is superior. Discuss possible explanations (task too easy/hard, metric "
            "insensitive, insufficient differentiation in methods)."
        )

    # Check 2: Control/simple baseline outperforms proposed method
    # BUG-P1: Respect metric_direction — "higher is better" vs "lower is better"
    _maximize = metric_direction == "maximize"
    baseline_val = None
    baseline_name = None
    proposed_val = None
    proposed_name = None
    for name, val in means.items():
        name_lower = name.lower()
        if any(tag in name_lower for tag in ("baseline", "control", "random", "vanilla")):
            if (
                baseline_val is None
                or (_maximize and val > baseline_val)
                or (not _maximize and val < baseline_val)
            ):
                baseline_val = val
                baseline_name = name
        elif any(tag in name_lower for tag in ("proposed", "our", "novel", "method")):
            if (
                proposed_val is None
                or (_maximize and val > proposed_val)
                or (not _maximize and val < proposed_val)
            ):
                proposed_val = val
                proposed_name = name

    if baseline_val is not None and proposed_val is not None:
        _baseline_wins = (
            (baseline_val > proposed_val) if _maximize else (baseline_val < proposed_val)
        )
        if _baseline_wins:
            advisories.append(
                f"NEGATIVE RESULT: Baseline '{baseline_name}' ({baseline_val:.4f}) "
                f"outperforms proposed method '{proposed_name}' ({proposed_val:.4f}). "
                "This is a NEGATIVE result. Do NOT claim the proposed method is superior. "
                "Frame as 'An Empirical Study of...' or 'When X Falls Short'. "
                "Discuss why the baseline won and what this implies for future work."
            )

    return advisories


# tasks/ars_integration_plan.md W1 producer: the LLM emits this
# easy-to-produce inline syntax while drafting prose (real markdown
# citations already use \cite{}/[key], so this is deliberately distinct
# and won't collide). _resolve_draft_anchors converts it into the real,
# hash-derived <!--berb-cite...--> marker via make_anchor — the LLM never
# supplies the anchor id itself, so it cannot forge one. Anchored on both
# sides, every character class bounded ({1,64}, {1,300}) — no
# nested/ambiguous quantifiers, ReDoS-safe by construction, matching
# berb/integrity/anchors.py's MARKER_RE discipline.
_RE_PSEUDO_ANCHOR = re.compile(
    r"\[\[berb-anchor:\s*([A-Za-z0-9_:.\-]{1,64})\s*\|\s*"
    r"(quote|page|section|paragraph)\s*\|\s*([^\]]{1,300})\]\]"
)


def _resolve_draft_anchors(draft: str) -> tuple[str, tuple[Anchor, ...]]:
    """Replace every ``berb-anchor`` pseudo-marker in *draft* with its
    final ``<!--berb-cite...-->`` marker, returning the transformed text
    alongside the ``Anchor`` objects built along the way.

    A pseudo-marker whose cite_key/kind/value fails ``make_anchor``'s
    validation is dropped entirely — both the literal pseudo-marker text
    and any claim to an anchor — rather than left as unparsed
    ``[[berb-anchor: ...]]`` text leaking into the paper. Pure and total;
    the caller wraps this in try/except anyway per this module's
    established "must not block drafting" discipline for anything that
    touches the draft after generation.
    """
    anchors: list[Anchor] = []

    def _replace(match: re.Match[str]) -> str:
        cite_key, kind, value = match.group(1), match.group(2), match.group(3).strip()
        anchor = make_anchor(cite_key, kind, value)
        if anchor is None:
            return ""
        anchors.append(anchor)
        return (
            f"<!--berb-cite key={anchor.cite_key} kind={anchor.kind.value} id={anchor.anchor_id}-->"
        )

    resolved = _RE_PSEUDO_ANCHOR.sub(_replace, draft)
    return resolved, tuple(anchors)


# ---------------------------------------------------------------------------
# PaperOrchestra PR4: Related Work digests and citation coverage. Thin I/O
# shells over berb/writing/reference_digest.py; both fail open to "nothing".
# ---------------------------------------------------------------------------


def _targeted_keys(run_dir: Path, verified_keys: set[str] | None) -> list[str]:
    """Cite keys stage 16 found for the outline's citation hints (PR6)."""
    data = _safe_json_loads(_read_prior_artifact(run_dir, "targeted_citations.json") or "[]", [])
    rows = data if isinstance(data, list) else []
    keys = [str(r["cite_key"]) for r in rows if isinstance(r, dict) and r.get("cite_key")]
    return list(dict.fromkeys(k for k in keys if verified_keys is None or k in verified_keys))


def _targeted_directives(
    run_dir: Path, draft: str, verified_keys: set[str] | None, top_n: int = 10
) -> list[str]:
    """A stage-19 directive naming the planned citations the draft left out (PR6).

    Kept apart from the PR4 shortlist ratio, which measures the screened
    literature only. Names at most *top_n* keys, as the PR4 directive does,
    so the reviser is not pushed to stuff citations.
    """
    try:
        cited = bracket_cite_keys(draft)
        missing = [k for k in _targeted_keys(run_dir, verified_keys) if k not in cited]
    except Exception:  # noqa: BLE001 - advisory; never fail the draft
        logger.warning("Stage 17: targeted citation check failed", exc_info=True)
        return []
    if not missing:
        return []
    # "available in the bibliography" is the phrase stage 19's citation-key rule admits.
    return [
        "The outline planned citations of these works, which are available in the "
        "bibliography and may be cited: " + ", ".join(f"[{k}]" for k in missing[:top_n]) + "."
    ]


def _jsonl_rows(text: str) -> list[dict[str, Any]]:
    rows = (_safe_json_loads(line, {}) for line in text.strip().splitlines())
    return [r for r in rows if isinstance(r, dict)]


def _related_work_digest_block(
    run_dir: Path,
    candidates_text: str,
    verified_keys: set[str] | None,
    rw: RelatedWorkConfig,
) -> str:
    try:
        cards: list[dict[str, str]] = []
        cards_dir = _find_prior_file(run_dir, "cards")
        if cards_dir is not None and cards_dir.is_dir():
            cards = [
                _rd.parse_card_md(p.read_text(encoding="utf-8"))
                for p in sorted(cards_dir.glob("*.md"))
            ]
        digests = _rd.build_digests(
            _jsonl_rows(candidates_text),
            _rd.index_cards(cards),
            verified_keys,
            gist_chars=rw.gist_chars,
            max_refs=rw.max_digest_refs,
        )
        logger.info(
            "Stage 17: %d reference digest(s) for Related Work (%d from cards)",
            sum(bool(d.gist) for d in digests),
            sum(d.source == "card" for d in digests),
        )
        return _rd.digest_block(digests, min_related_work_cites=rw.min_related_work_cites)
    except Exception:  # noqa: BLE001 - grounding is optional; fall back to the plain prompt
        logger.warning("Stage 17: reference digests unavailable", exc_info=True)
        return ""


def _coverage_directives(
    run_dir: Path,
    draft: str,
    candidates_text: str,
    verified_keys: set[str] | None,
    rw: RelatedWorkConfig,
) -> list[str]:
    try:
        keys = _rd.ranked_shortlist_keys(
            _jsonl_rows(_read_prior_artifact(run_dir, "shortlist.jsonl") or ""),
            _jsonl_rows(candidates_text),
            verified_keys,
        )
        report = _rd.coverage_report(draft, keys)
        logger.info(
            "Stage 17: citation coverage — %d unique, %s in Related Work, %.0f%% of shortlist",
            report.unique_cited,
            report.rw_cited,
            report.shortlist_ratio * 100,
        )
        return _rd.coverage_directives(
            report,
            min_shortlist_coverage=rw.min_shortlist_coverage,
            min_related_work_cites=rw.min_related_work_cites,
        )
    except Exception:  # noqa: BLE001 - coverage is advisory; never fail the draft
        logger.warning("Stage 17: citation coverage check failed", exc_info=True)
        return []


@register_stage(
    stage=Stage.PAPER_DRAFT,
    depends_on=frozenset({Stage.PAPER_OUTLINE}),
    contract=StageContract(
        stage=Stage.PAPER_DRAFT,
        input_files=("outline.md", "selection_bias.json"),
        output_files=("paper_draft.md",),
        dod="Full paper draft with all sections written",
        error_code="E17_DRAFT_FAIL",
    ),
)
def _execute_paper_draft(
    stage_dir: Path,
    run_dir: Path,
    config: RCConfig,
    adapters: AdapterBundle,
    *,
    llm: LLMClient | None = None,
    prompts: PromptManager | None = None,
) -> StageResult:
    outline = _read_prior_artifact(run_dir, "outline.md") or ""
    # PR5: stage 16 writes outline.json only under writing.outline.structured.
    plan = _load_outline_plan(run_dir)
    plan_figures = _stage14_figure_inventory(run_dir) if plan is not None else {}
    plan_assigns_figures = plan is not None and any(s.figure_ids for s in plan.sections)
    preamble = _build_context_preamble(
        config,
        run_dir,
        include_goal=True,
        include_hypotheses=True,
        include_analysis=True,
        include_experiment_data=True,  # WS-5.1: inject real experiment data
        include_closest_work=True,
    )
    preamble += _run_statements(run_dir)  # every part of the paper needs the verdicts

    # BUG-222: Read PROMOTED BEST experiment_summary for the paper prompt.
    # Previous code (R21-1) picked the "richest" experiment_summary across
    # all stage-14* dirs.  After REFINE regression, a later iteration with
    # more conditions but worse quality could win, feeding the LLM regressed
    # data.  Now: prefer experiment_summary_best.json (written by
    # _promote_best_stage14()), fall back to richest stage-14* for
    # non-REFINE runs.
    exp_summary_text = None
    _best_path = run_dir / "experiment_summary_best.json"
    if _best_path.is_file():
        try:
            _text = _best_path.read_text(encoding="utf-8")
            _parsed = _safe_json_loads(_text, {})
            if isinstance(_parsed, dict) and (
                _parsed.get("condition_summaries") or _parsed.get("metrics_summary")
            ):
                exp_summary_text = _text
                logger.info("BUG-222: Using promoted experiment_summary_best.json")
        except OSError:
            pass
    if exp_summary_text is None:
        # Fallback: pick richest stage-14* (pre-BUG-222 behavior)
        _best_metric_count = 0
        for _s14_dir in sorted(run_dir.glob("stage-14*")):
            _candidate = _s14_dir / "experiment_summary.json"
            if _candidate.is_file():
                _text = _candidate.read_text(encoding="utf-8")
                _parsed = _safe_json_loads(_text, {})
                if isinstance(_parsed, dict):
                    _mcount = _parsed.get("total_metric_keys", 0) or len(
                        _parsed.get("metrics_summary", {})
                    )
                    _paired_count = len(_parsed.get("paired_comparisons", []))
                    _cond_count = len(_parsed.get("condition_summaries", {}))
                    _score = _mcount + _paired_count * 10 + _cond_count * 5
                    if _score > _best_metric_count:
                        _best_metric_count = _score
                        exp_summary_text = _text
                        logger.info(
                            "R21-1 fallback: Selected %s (score=%d)",
                            _s14_dir.name,
                            _score,
                        )
        if exp_summary_text is None:
            exp_summary_text = _read_prior_artifact(run_dir, "experiment_summary.json")
    exp_metrics_instruction = ""
    has_real_metrics = False
    _verified_registry = None  # Phase 1: anti-fabrication verified data registry
    # BUG-108: Load refinement_log so VerifiedRegistry has per-iteration metrics
    _refinement_log_for_vr: dict | None = None
    _rl_candidates = sorted(
        run_dir.glob("stage-13*/refinement_log.json"), key=_stage_rank, reverse=True
    )
    _rl_path = _rl_candidates[0] if _rl_candidates else None
    if _rl_path and _rl_path.is_file():
        try:
            _refinement_log_for_vr = json.loads(_rl_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    if exp_summary_text:
        exp_summary = _safe_json_loads(exp_summary_text, {})
        # Phase 1: Build VerifiedRegistry from experiment data
        if isinstance(exp_summary, dict):
            try:
                from berb.pipeline.verified_registry import VerifiedRegistry

                # BUG-222: Use best_only=True to ensure paper tables reflect
                # only the promoted best iteration, not regressed data
                _verified_registry = VerifiedRegistry.from_run_dir(
                    run_dir,
                    metric_direction=config.experiment.metric_direction,
                    best_only=True,
                )
                logger.info(
                    "Stage 17: VerifiedRegistry — %d verified values, %d conditions",
                    len(_verified_registry.values),
                    len(_verified_registry.condition_names),
                )
            except Exception as _vr_exc:
                logger.warning("Stage 17: Failed to build VerifiedRegistry: %s", _vr_exc)
        if isinstance(exp_summary, dict) and exp_summary.get("metrics_summary"):
            has_real_metrics = True
            exp_metrics_instruction = (
                "\n\nIMPORTANT: Use the ACTUAL experiment results provided in the context. "
                "All numbers in the Results and Experiments sections MUST reference real data. "
                "Do NOT write 'no quantitative results yet' or use placeholder numbers. "
                "Cite specific metrics with their actual values.\n"
            )

    # Collect raw experiment stdout metrics as hard constraint for the paper
    raw_metrics_block, _has_parsed_metrics = _collect_raw_experiment_metrics(run_dir)
    if raw_metrics_block:
        # BUG-23: Raw stdout alone is not sufficient — require either
        # metrics_summary data, parsed metrics from run JSONs,
        # OR at least 3 condition= patterns in raw block
        _has_condition_pattern = (
            len(re.findall(r"condition[=:]", raw_metrics_block, re.IGNORECASE)) >= 3
        )
        if has_real_metrics or _has_parsed_metrics or _has_condition_pattern:
            has_real_metrics = True
        exp_metrics_instruction += raw_metrics_block
        exp_metrics_instruction += _collect_experiment_setup(run_dir)

    # R18-1 + R19-6: Inject paired statistical comparisons AND condition summaries
    if exp_summary_text:
        exp_summary_parsed = _safe_json_loads(exp_summary_text, {})
        if isinstance(exp_summary_parsed, dict):
            # R19-6: Inject experiment scale header so LLM knows the data richness
            _total_conds = exp_summary_parsed.get("total_conditions")
            _total_mkeys = exp_summary_parsed.get("total_metric_keys")
            if _total_conds or _total_mkeys:
                scale_block = "\n\n## EXPERIMENT SCALE\n"
                if _total_conds:
                    scale_block += f"- Total conditions tested: {_total_conds}\n"
                if _total_mkeys:
                    scale_block += f"- Total metric keys collected: {_total_mkeys}\n"
                _conds = _verified_registry.conditions if _verified_registry else {}
                if any(c.n_seeds >= 2 for c in _conds.values()) or any(
                    value and key.endswith("_std")
                    for cond in (exp_summary_parsed.get("condition_summaries") or {}).values()
                    for key, value in cond.get("metrics", {}).items()
                ):
                    scale_block += (
                        "- This is a MULTI-SEED experiment. Report mean +/- std across seeds.\n"
                        "- Do NOT describe results as 'single run' or 'preliminary'.\n"
                    )
                exp_metrics_instruction += scale_block

            # Improvement B: Inject seed insufficiency warnings
            _seed_warns = exp_summary_parsed.get("seed_insufficiency_warnings", [])
            if _seed_warns:
                _sw_block = (
                    "\n\n## SEED INSUFFICIENCY WARNINGS\n"
                    "Some conditions were run with fewer than 3 seeds. "
                    "Results for these conditions MUST be footnoted as preliminary.\n"
                    "All tables MUST show mean ± std format. Single-run values "
                    "MUST be footnoted with '†single seed — interpret with caution'.\n"
                )
                for _sw in _seed_warns:
                    _sw_block += f"- {_sw}\n"
                exp_metrics_instruction += _sw_block

            # R19-6 + R33: Inject condition summaries with CIs
            cond_summaries = exp_summary_parsed.get("condition_summaries", {})
            if isinstance(cond_summaries, dict) and cond_summaries:
                cond_block = "\n\n## PER-CONDITION SUMMARY (use in Results tables)\n"
                for cname, cdata in sorted(cond_summaries.items()):
                    cond_block += f"\n### {cname}\n"
                    if not isinstance(cdata, dict):
                        continue
                    sr = cdata.get("success_rate")
                    if sr is not None:
                        try:
                            cond_block += f"- Success rate: {float(sr):.1%}\n"
                        except (ValueError, TypeError):
                            cond_block += f"- Success rate: {sr}\n"
                    ns = cdata.get("n_seeds") or cdata.get("n_seed_metrics")
                    if ns:
                        cond_block += f"- Seeds: {ns}\n"
                    ci_lo = cdata.get("ci95_low")
                    ci_hi = cdata.get("ci95_high")
                    if ci_lo is not None and ci_hi is not None:
                        try:
                            cond_block += (
                                f"- Bootstrap 95% CI: [{float(ci_lo):.4f}, {float(ci_hi):.4f}]\n"
                            )
                        except (ValueError, TypeError):
                            cond_block += f"- Bootstrap 95% CI: [{ci_lo}, {ci_hi}]\n"
                    cm = cdata.get("metrics") or {}
                    if isinstance(cm, dict) and cm:
                        for mk, mv in sorted(cm.items()):
                            if isinstance(mv, (int, float)):
                                cond_block += f"- {mk}: {mv:.4f}\n"
                            else:
                                cond_block += f"- {mk}: {mv}\n"
                exp_metrics_instruction += cond_block

            # R18-1: Inject paired statistical comparisons
            paired = exp_summary_parsed.get("paired_comparisons", [])
            if paired:
                paired_block = "\n\n## PAIRED STATISTICAL COMPARISONS (use these in Results)\n"
                paired_block += f"Total: {len(paired)} paired tests computed.\n"
                for pc in paired:
                    if not isinstance(pc, dict):
                        continue
                    method = pc.get("method", "?")
                    baseline = pc.get("baseline", "?")
                    regime = pc.get("regime", "all")
                    md = pc.get("mean_diff", "?")
                    sd = pc.get("std_diff", "?")
                    ts = pc.get("t_stat", "?")
                    pv = pc.get("p_value", "?")
                    ci_lo = pc.get("ci95_low")
                    ci_hi = pc.get("ci95_high")
                    ci_str = ""
                    if ci_lo is not None and ci_hi is not None:
                        try:
                            ci_str = f", 95% CI [{float(ci_lo):.3f}, {float(ci_hi):.3f}]"
                        except (ValueError, TypeError):
                            ci_str = f", 95% CI [{ci_lo}, {ci_hi}]"
                    paired_block += (
                        f"- {method} vs {baseline} (regime={regime}): "
                        f"mean_diff={md}, std_diff={sd}, "
                        f"t={ts}, p={pv}{ci_str}\n"
                    )
                exp_metrics_instruction += paired_block

            # R24: Method naming map — translate generic condition labels
            _cond_names = (
                list(cond_summaries.keys())
                if isinstance(cond_summaries, dict) and cond_summaries
                else []
            )
            if _cond_names and not is_numerical_study(config.research.topic):
                naming_block = (
                    "\n\n## METHOD NAMING (CRITICAL — do NOT use generic labels in the paper)\n"
                    "The condition labels below come from the experiment code. In the paper, "
                    "you MUST use DESCRIPTIVE algorithm names, not generic labels.\n"
                    "- If a condition name is already descriptive (e.g., 'random_search', "
                    "'bayesian_optimization', 'ppo_policy'), use it directly as a proper name.\n"
                    "- If a condition name is generic (e.g., 'baseline_1', 'method_variant_1'), "
                    "you MUST infer the algorithm from the experiment code/context and use the "
                    "real algorithm name (e.g., 'Random Search', 'Bayesian Optimization', "
                    "'PPO', 'Curiosity-Driven RL').\n"
                    "- NEVER write `baseline_1` or `method_variant_1` in the paper text.\n"
                    f"- Conditions to name: {_cond_names}\n"
                )
                exp_metrics_instruction += naming_block

            # IMP-8: Inject broken ablation warnings
            empty_warnings = exp_summary_parsed.get("empty_result_warnings", [])
            if empty_warnings:
                exp_metrics_instruction += (
                    "\n\n## CONDITIONS THAT MEASURED NOTHING (DO NOT discuss as valid results)\n"
                    "Draw no conclusion from these conditions and claim no gain over them. "
                    "Name them ONLY in the Limitations:\n"
                    + "".join(f"- {_ew}\n" for _ew in empty_warnings)
                )

            abl_warnings = exp_summary_parsed.get("ablation_warnings", [])
            if abl_warnings:
                broken_block = (
                    "\n\n## BROKEN ABLATIONS (DO NOT discuss as valid results)\n"
                    "The following ablation conditions produced IDENTICAL outputs, "
                    "indicating implementation bugs. Do NOT present their differences "
                    "as findings. Mention them ONLY in a 'Limitations' sub-section "
                    "as known implementation issues:\n"
                )
                for _aw in abl_warnings:
                    broken_block += f"- {_aw}\n"
                broken_block += (
                    "\nIf you reference these conditions, state explicitly: "
                    "'Due to an implementation defect, conditions X and Y produced "
                    "identical outputs; their comparison is therefore uninformative.'\n"
                )
                exp_metrics_instruction += broken_block

            # R25: Statistical table format requirement
            if paired:
                stat_table_block = (
                    "\n\n## STATISTICAL TABLE REQUIREMENT (MANDATORY in Results section)\n"
                    "The Results section MUST include a statistical comparison table with columns:\n"
                    "| Comparison | Mean Diff | Std Diff | t-statistic | p-value | Significance |\n"
                    "Use the PAIRED STATISTICAL COMPARISONS data above to fill this table.\n"
                    "Mark significance: *** (p<0.001), ** (p<0.01), * (p<0.05), n.s.\n"
                    "This is non-negotiable — a top-venue paper MUST have statistical tests.\n"
                )
                exp_metrics_instruction += stat_table_block

            # R26: Metric definition requirement
            exp_metrics_instruction += (
                "\n\n## METRIC DEFINITIONS (MANDATORY in Experiments section)\n"
                "The Experiments section MUST define each metric:\n"
                "- **Primary metric**: what it measures, how it is computed, range, direction "
                "(higher/lower is better), and units if applicable.\n"
                "- **Secondary metric**: same details.\n"
                "- For time-to-event metrics: explain the horizon, what constitutes success, "
                "and how failures are handled (e.g., set to max horizon).\n"
                "- These definitions MUST appear BEFORE any results tables.\n"
            )

            # R27: Multi-seed framing enforcement
            _any_seeds = (
                any((cond_summaries.get(c) or {}).get("n_seed_metrics", 0) > 1 for c in _cond_names)
                if _cond_names
                else False
            )
            if _any_seeds:
                exp_metrics_instruction += (
                    "\n\n## MULTI-SEED EXPERIMENT FRAMING (CRITICAL)\n"
                    "This experiment uses MULTIPLE independent random seeds per condition.\n"
                    "- Report mean +/- std (or SE) for all metrics.\n"
                    "- NEVER describe this as 'a single run' or '1 benchmark-artifact run'.\n"
                    "- Frame as: 'We evaluate each method across N seeds per regime.'\n"
                    "- The seed-level data IS the evidence base — it is NOT a single observation.\n"
                    "- Include per-regime breakdowns (easy vs hard) as separate rows in tables.\n"
                )

    # BUG-003: Inject actual evaluated datasets as a hard constraint
    if exp_summary_text:
        _ds_parsed = _safe_json_loads(exp_summary_text, {})
        if isinstance(_ds_parsed, dict):
            _datasets: set[str] = set()
            # Extract from condition names (often contain dataset info)
            for _cname in (_ds_parsed.get("condition_summaries") or {}).keys():
                _datasets.add(str(_cname))
            # Extract from explicit "datasets" field if present
            for _ds in _ds_parsed.get("datasets") or []:
                if isinstance(_ds, str):
                    _datasets.add(_ds)
            # Extract from "benchmark" or "dataset" fields
            for _key in ("benchmark", "dataset", "dataset_name"):
                _dv = _ds_parsed.get(_key)
                if isinstance(_dv, str) and _dv:
                    _datasets.add(_dv)
            if _datasets:
                exp_metrics_instruction += (
                    "\n\n## ACTUAL EVALUATED DATASETS (HARD CONSTRAINT)\n"
                    "The following datasets/conditions were ACTUALLY tested in experiments:\n"
                    + "".join(f"- {d}\n" for d in sorted(_datasets))
                    + "\nCRITICAL: Do NOT claim evaluation on any dataset not listed above.\n"
                    "Do NOT fabricate results for datasets you did not run experiments on.\n"
                    "If you reference other datasets, clearly state they are 'not evaluated "
                    "in this work' or are 'left for future work'.\n"
                )

    # P7: Ablation effectiveness check
    _ranks = not is_numerical_study(config.research.topic)  # some value is better
    if exp_summary_text and _ranks:
        _exp_parsed_p7 = _safe_json_loads(exp_summary_text, {})
        if isinstance(_exp_parsed_p7, dict):
            _abl_warnings = _check_ablation_effectiveness(_exp_parsed_p7)
            if _abl_warnings:
                _abl_block = (
                    "\n\n## ABLATION EFFECTIVENESS WARNINGS\n"
                    "The following ablations showed minimal effect (within 5% of baseline). "
                    "Discuss this honestly — it may indicate the ablated component is not "
                    "important, or the ablation was not properly implemented:\n"
                )
                for _aw in _abl_warnings:
                    _abl_block += f"- {_aw}\n"
                exp_metrics_instruction += _abl_block
                logger.warning("P7: Ablation effectiveness warnings: %s", _abl_warnings)

    # P10: Contradiction detection
    if exp_summary_text and _ranks:
        _exp_parsed_p10 = _safe_json_loads(exp_summary_text, {})
        if isinstance(_exp_parsed_p10, dict):
            _contradictions = _detect_result_contradictions(
                _exp_parsed_p10, metric_direction=config.experiment.metric_direction
            )
            if _contradictions:
                _contra_block = (
                    "\n\n## RESULT INTERPRETATION ADVISORIES (CRITICAL — read before writing)\n"
                )
                for _ca in _contradictions:
                    _contra_block += f"- {_ca}\n"
                exp_metrics_instruction += _contra_block
                logger.warning("P10: Contradiction advisories: %s", _contradictions)

    # R10: HARD BLOCK — refuse to write paper when all data is simulated
    all_simulated = True
    for stage_subdir in sorted(run_dir.glob("stage-*/runs")):
        if _is_archived_stage_path(stage_subdir):
            continue
        for run_file in sorted(stage_subdir.glob("*.json")):
            if run_file.name == "results.json":
                continue
            try:
                _payload = json.loads(run_file.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if isinstance(_payload, dict) and _payload.get("status") != "simulated":
                all_simulated = False
                break
        if not all_simulated:
            break

    if all_simulated:
        logger.error(
            "BLOCKED: All experiment data is simulated (mode='simulated'). "
            "Cannot write a paper based on formulaic fake data. "
            "Switch to experiment.mode='sandbox' and re-run."
        )
        (stage_dir / "paper_draft.md").write_text(
            "# Paper Draft Blocked\n\n"
            "**Reason**: All experiment results are from simulated mode "
            "(formulaic data: `0.3 + idx * 0.03`). "
            "These are not real experimental results.\n\n"
            "**Action Required**: Set `experiment.mode: 'sandbox'` in "
            "config.arc.yaml and re-run the pipeline.",
            encoding="utf-8",
        )
        return StageResult(
            stage=Stage.PAPER_DRAFT,
            status=StageStatus.FAILED,
            artifacts=("paper_draft.md",),
            evidence_refs=(),
        )

    # R4-2: HARD BLOCK — refuse to write paper with no real data (ML/empirical domains)
    # For non-empirical domains (math proofs, theoretical economics), allow proceeding
    _domain_id, _domain_name, _domain_venues = _detect_domain(
        config.research.topic, config.research.domains
    )
    _empirical_domains = {"ml", "dynamics", "engineering", "biology", "chemistry"}
    if not has_real_metrics:
        if _domain_id in _empirical_domains:
            logger.error(
                "BLOCKED: Cannot write paper — experiment produced NO metrics. "
                "The pipeline will not fabricate results."
            )
            (stage_dir / "paper_draft.md").write_text(
                "# Paper Draft Blocked\n\n"
                "**Reason**: Experiment stage produced no metrics (status: failed/timeout). "
                "Cannot write a paper without real experimental data.\n\n"
                "**Action Required**: Fix experiment execution or increase time_budget_sec.",
                encoding="utf-8",
            )
            return StageResult(
                stage=Stage.PAPER_DRAFT,
                status=StageStatus.FAILED,
                artifacts=("paper_draft.md",),
                evidence_refs=(),
            )
        else:
            logger.warning(
                "No experiment metrics found, but domain '%s' may be non-empirical "
                "(theoretical/mathematical). Proceeding with paper draft.",
                _domain_name,
            )

    # R11-5: Experiment quality minimum threshold before paper writing
    # Parse analysis.md for quality rating and condition completeness
    analysis_text = _read_best_analysis(run_dir)
    _quality_warnings: list[str] = []

    # Check 1: Was the analysis quality rating very low?
    import re as _re_q

    _rating_match = _re_q.search(
        r"(?:quality\s+rating|result\s+quality)[:\s]*\**(\d+)\s*/\s*10",
        analysis_text,
        _re_q.IGNORECASE,
    )
    if _rating_match:
        _analysis_rating = int(_rating_match.group(1))
        if _analysis_rating <= 3:
            _quality_warnings.append(f"Analysis rated experiment quality {_analysis_rating}/10")
        # BUG-23: If quality rating is ≤ 2, force has_real_metrics = False
        # to prevent fabricated results even if stdout had stray numbers.
        # R5-BUG-05: Skip override when _has_parsed_metrics is True — the
        # analysis.md may be stale (from pre-refinement Stage 14) while
        # Stage 13 refinement produced real parsed metrics.
        if _analysis_rating <= 2 and has_real_metrics and not _has_parsed_metrics:
            logger.warning(
                "BUG-23 guard: Analysis quality %d/10 \u2264 2 — "
                "overriding has_real_metrics to False (experiment likely failed)",
                _analysis_rating,
            )
            has_real_metrics = False

    # Check 2: Are baselines missing?
    _analysis_lower = analysis_text.lower()
    # "No baseline beats ours" is a result, and "no bootstrap" is not about a baseline.
    if "baseline" in _analysis_lower and re.search(
        r"\bno (?:bo|random search|baselines?)\b(?! (?:\w+ )?"
        r"(?:beat|outperform|exceed|surpass|match|reach|achiev|fail)\w*)"
        r"|baselines are missing|missing baselines|baseline coverage is missing",
        _analysis_lower,
    ):
        _quality_warnings.append("Baselines appear to be missing from results")

    # Check 3: Is the metric undefined?
    if any(
        phrase in _analysis_lower
        for phrase in [
            "metric is undefined",
            "primary_metric is undefined",
            "undefined metric",
            "metric undefined",
        ]
    ):
        _quality_warnings.append("Primary metric is undefined (direction/units/formula unknown)")

    # Check 4: Very few conditions completed
    _condition_count = len(
        _re_q.findall(
            r"condition[=:\s]+\w+.*?(?:mean|primary_metric)",
            raw_metrics_block or "",
            _re_q.IGNORECASE,
        )
    )

    if _quality_warnings:
        _warning_block = "\n".join(f"  - {w}" for w in _quality_warnings)
        logger.warning(
            "Stage 17: Experiment quality concerns detected before paper writing:\n%s",
            _warning_block,
        )
        # Inject quality warnings into the paper writing prompt so the LLM
        # writes an appropriately hedged paper
        exp_metrics_instruction += (
            "\n\n## EXPERIMENT QUALITY WARNINGS (address these honestly in the paper)\n"
            + "\n".join(f"- {w}" for w in _quality_warnings)
            + "\n\nBecause of these issues, the paper MUST:\n"
            "- Use hedged language ('preliminary', 'pilot', 'initial exploration')\n"
            "- NOT claim definitive comparisons between methods\n"
            "- Dedicate a substantial Limitations section to these gaps\n"
            "- Frame the contribution as methodology/framework, not empirical findings\n"
        )
        # Save warnings for tracking
        (stage_dir / "quality_warnings.json").write_text(
            json.dumps(_quality_warnings, indent=2), encoding="utf-8"
        )

    # Phase 1: Inject pre-built results tables from VerifiedRegistry
    if _verified_registry is not None:
        try:
            from berb.templates.results_table_builder import (
                build_condition_whitelist,
                build_results_tables,
            )

            _prebuilt_tables = build_results_tables(
                _verified_registry,
                metric_direction=""
                if is_numerical_study(config.research.topic)
                else _verified_registry.metric_direction,
            )
            _condition_whitelist = build_condition_whitelist(_verified_registry)
            if _prebuilt_tables:
                _tables_block = "\n\n".join(t.latex_code for t in _prebuilt_tables)
                exp_metrics_instruction += (
                    "\n\n## PRE-BUILT RESULTS TABLES (MANDATORY — copy verbatim)\n"
                    "The tables below were AUTO-GENERATED from verified experiment data.\n"
                    "You MUST include these tables in the Results section EXACTLY as shown.\n"
                    "Do NOT modify any numbers. Do NOT add rows with fabricated data.\n"
                    "You MAY adjust formatting (bold, alignment) but NOT numerical values.\n\n"
                    + _tables_block
                )
                logger.info("Stage 17: Injected pre-built results tables into prompt")
            if _condition_whitelist:
                exp_metrics_instruction += (
                    "\n\n## VERIFIED CONDITIONS (ONLY mention these in the paper)\n"
                    + _condition_whitelist
                    + "\nDo NOT discuss conditions not in this list. Do NOT invent new conditions.\n"
                )
        except Exception as _tb_exc:
            logger.warning("Stage 17: Failed to build pre-built tables: %s", _tb_exc)

    # R4-2: Anti-fabrication data integrity instruction
    exp_metrics_instruction += (
        "\n\n## CRITICAL: Data Integrity Rules\n"
        "- You may ONLY report numbers that appear in the experiment data above\n"
        "- If the experiment data is incomplete (fewer conditions than planned), report\n"
        "  ONLY the conditions that were actually run\n"
        "- Do NOT extrapolate, interpolate, or 'fill in' missing cells in tables\n"
        "- Do NOT invent confidence intervals, p-values, or statistical tests unless\n"
        "  the actual data supports them\n"
        "- If only N conditions completed, simply report results for those N conditions\n"
        "  without repeating apologies or disclaimers about missing conditions\n"
        "- Any table cell without real data must show '\u2014' (not a plausible number)\n"
        "- FORBIDDEN: generating numbers that 'look right' based on your training data\n"
    )

    # IMP-6 + FA: Inject chart references into paper draft prompt
    # Prefer FigureAgent's figure_plan.json (rich descriptions) over raw file scan
    # BUG-FIX: figure_plan.json may be a list (from FigureAgent planner) or a dict
    # (from executor overwrite).  The orchestrator writes a list at planning time;
    # the executor overwrites with a dict only when figure_count > 0.  If the
    # FigureAgent renders 0 charts the list persists, and calling .get() on it
    # raises AttributeError.
    _fa_descriptions = ""
    # BUG-178: Iterate in reverse order so we read the LATEST stage-14
    # iteration's figure plan, matching Stage 22 which copies charts
    # from the newest iteration.
    for _s14_dir in sorted(run_dir.glob("stage-14*"), key=_stage_rank, reverse=True):
        # Prefer the final plan (dict with figure_descriptions) if it exists
        for _fp_name in ("figure_plan_final.json", "figure_plan.json"):
            _fp_path = _s14_dir / _fp_name
            if not _fp_path.exists():
                continue
            try:
                _fp_data = json.loads(_fp_path.read_text(encoding="utf-8"))
                if isinstance(_fp_data, dict):
                    _fa_descriptions = _fp_data.get("figure_descriptions", "")
                elif isinstance(_fp_data, list) and _fp_data:
                    # List format from FigureAgent planner — synthesize descriptions
                    _desc_parts = ["## PLANNED FIGURES (from figure plan)\n"]
                    for _fig in _fp_data:
                        if isinstance(_fig, dict):
                            _fid = _fig.get("figure_id", "unnamed")
                            _ftitle = _fig.get("title", "")
                            _fcap = _fig.get("caption", "")
                            _fsec = _fig.get("section", "results")
                            _desc_parts.append(f"- **{_fid}** ({_fsec}): {_ftitle}\n  {_fcap}")
                    if len(_desc_parts) > 1:
                        _fa_descriptions = "\n".join(_desc_parts)
            except (json.JSONDecodeError, OSError):
                pass
            if _fa_descriptions:
                break
        if _fa_descriptions:
            break

    if plan_assigns_figures:
        # PR5: the outline slices embed each figure in its section instead.
        logger.info("Stage 17: outline assigns figures per section; figure list not injected")
    elif _fa_descriptions:
        exp_metrics_instruction += "\n\n" + _fa_descriptions
        logger.info("Stage 17: Injected FigureAgent figure descriptions into paper draft prompt")
    else:
        # Fallback: scan for chart files from the LATEST stage-14 iteration
        # BUG-178: Must use reverse order to match Stage 22 chart copy behavior
        _chart_files: list[str] = []
        for _s14_dir in sorted(run_dir.glob("stage-14*"), key=_stage_rank, reverse=True):
            _charts_path = _s14_dir / "charts"
            if _charts_path.is_dir():
                _found = sorted(_charts_path.glob("*.png"))
                if _found:
                    _chart_files = [f.name for f in _found]
                    break  # Use only the latest iteration's charts
        if _chart_files:
            _chart_block = (
                "\n\n## AVAILABLE FIGURES (embed in the paper)\n"
                "The following figures were generated from actual experiment data. "
                "You MUST reference at least 1-2 of these in the Results section "
                "using markdown image syntax: `![Caption](charts/filename.png)`\n\n"
            )
            for _cf_name in _chart_files:
                _label = _cf_name.replace("_", " ").replace(".png", "").title()
                _chart_block += f"- `charts/{_cf_name}` \u2014 {_label}\n"
            _chart_block += (
                "\nFor each figure referenced, write a descriptive caption and "
                "discuss what the figure shows in 2-3 sentences.\n"
            )
            exp_metrics_instruction += _chart_block
            logger.info(
                "Stage 17: Injected %d chart references into paper draft prompt",
                len(_chart_files),
            )

    # P5: Extract hyperparameters from results.json for paper Method section
    _hp_table = ""
    for _s14_dir in sorted(run_dir.glob("stage-14*")):
        for _run_file in sorted(_s14_dir.glob("runs/*.json")):
            try:
                _run_data = json.loads(_run_file.read_text(encoding="utf-8"))
                if isinstance(_run_data, dict) and _run_data.get("hyperparameters"):
                    _hp = _run_data["hyperparameters"]
                    if isinstance(_hp, dict) and _hp:
                        _hp_table = (
                            "\n\n## HYPERPARAMETERS (include as a table in the Method section)\n"
                        )
                        _hp_table += "| Hyperparameter | Value |\n|---|---|\n"
                        for _hk, _hv in sorted(_hp.items()):
                            _hp_table += f"| {_hk} | {_hv} |\n"
                        _hp_table += (
                            "\nThis table MUST appear in the Method/Experiments section. "
                            "Include ALL hyperparameters used, with justification for key choices.\n"
                        )
                        break
            except (json.JSONDecodeError, OSError):
                continue
        if _hp_table:
            break
    # Also check staging dirs for results.json
    if not _hp_table:
        for _staging_dir in sorted(run_dir.glob("stage-*/runs/_docker_*")):
            _rjson = _staging_dir / "results.json"
            if _rjson.is_file():
                try:
                    _rdata = json.loads(_rjson.read_text(encoding="utf-8"))
                    if isinstance(_rdata, dict) and _rdata.get("hyperparameters"):
                        _hp = _rdata["hyperparameters"]
                        if isinstance(_hp, dict) and _hp:
                            _hp_table = "\n\n## HYPERPARAMETERS (include as a table in the Method section)\n"
                            _hp_table += "| Hyperparameter | Value |\n|---|---|\n"
                            for _hk, _hv in sorted(_hp.items()):
                                _hp_table += f"| {_hk} | {_hv} |\n"
                            _hp_table += (
                                "\nThis table MUST appear in the Method/Experiments section. "
                                "Include ALL hyperparameters used, with justification for key choices.\n"
                            )
                            break
                except (json.JSONDecodeError, OSError):
                    continue
    if _hp_table:
        exp_metrics_instruction += _hp_table

    # F2.6: Build citation list from references.bib / candidates with cite_keys
    citation_instruction = ""
    citable = _citable_rows(run_dir, config)
    bib_text = _pre_draft_text(run_dir, "references.bib")
    if citable:
        bib_text = _remove_bibtex_entries(
            bib_text,
            set(_known_papers(run_dir).values()) - {str(r.get("cite_key")) for r in citable},
        )
    # P0-02: gates which candidates.jsonl rows become citable below. Without
    # this, the pre-verification pass computed a hallucination-filtered
    # bib_text and never used it — the prompt was built from unfiltered
    # candidates.jsonl regardless of verification results.
    verified_keys: set[str] | None = None

    # P3: Pre-verify citations before paper draft — remove hallucinated refs
    if bib_text and bib_text.strip():
        from berb.literature.verify import (
            filter_verified_bibtex,
            parse_bibtex_entries,
        )
        from berb.literature.verify import (
            verify_citations as _verify_cit,
        )

        try:
            _pre_report = _verify_cit(bib_text, inter_verify_delay=0.5)
            _kept = _pre_report.verified + _pre_report.suspicious
            _removed = _pre_report.hallucinated
            if _removed > 0:
                bib_text = filter_verified_bibtex(bib_text, _pre_report, include_suspicious=True)
                (stage_dir / "references_preverified.bib").write_text(bib_text, encoding="utf-8")
                logger.info(
                    "P3: Pre-verification kept %d/%d citations (removed %d hallucinated)",
                    _kept,
                    _pre_report.total,
                    _removed,
                )
            verified_keys = {e["key"] for e in parse_bibtex_entries(bib_text) if e.get("key")}
        except Exception as exc:
            logger.warning("P3: Pre-verification failed, using original bib: %s", exc)

    candidates_text = "\n".join(json.dumps(row) for row in citable)
    if candidates_text:
        cite_lines: list[str] = []
        for row_text in candidates_text.strip().splitlines():
            row = _safe_json_loads(row_text, {})
            if isinstance(row, dict) and row.get("cite_key"):
                if verified_keys is not None and row["cite_key"] not in verified_keys:
                    continue
                authors_info = ""
                if isinstance(row.get("authors"), list) and row["authors"]:
                    first_author = row["authors"][0]
                    if isinstance(first_author, dict):
                        # BUG-38: name may be non-str (tuple/list) — force str
                        _name = first_author.get("name", "")
                        authors_info = _name if isinstance(_name, str) else str(_name)
                    elif isinstance(first_author, str):
                        authors_info = first_author
                    if len(row["authors"]) > 1:
                        authors_info += " et al."
                title = row.get("title", "")
                cite_lines.append(
                    f'- [{row["cite_key"]}] \u2192 TITLE: "{title}" '
                    f"| {authors_info} "
                    f"({row.get('venue', '')}, {row.get('year', '')}, "
                    f"cited {row.get('citation_count', 0)} times) "
                    f"| ONLY cite this key when discussing: {title}"
                )
        if cite_lines:
            citation_instruction = (
                "\n\nAVAILABLE REFERENCES (use [cite_key] to cite in the text):\n"
                + "\n".join(cite_lines)
                + "\n\nCRITICAL CITATION RULES:\n"
                "- In the body text, cite using [cite_key] format, e.g. [smith2024transformer].\n"
                "- Do NOT write a References section \u2014 it will be auto-generated from the bibliography file.\n"
                "- Do NOT invent any references or arXiv IDs not in the above list.\n"
                "- You may cite a subset, but NEVER fabricate citations or change arXiv IDs.\n"
                "- SEMANTIC MATCHING: Before citing a reference, verify that its TITLE matches\n"
                "  the concept you are discussing. Do NOT use an unrelated cite_key just\n"
                "  because it sounds similar.\n"
                "- If no reference in the list matches the concept you want to cite,\n"
                "  write 'prior work has shown...' WITHOUT a citation, rather than using\n"
                "  a mismatched reference.\n"
                "- Each [cite_key] MUST correspond to the paper whose title is shown\n"
                "  next to that key in the list above. Cross-check before citing.\n"
                "\nCITATION QUANTITY & QUALITY CONSTRAINTS:\n"
                "- Cite 25-40 unique references in the paper body. The Related Work\n"
                "  section alone should cite at least "
                f"{config.writing.related_work.min_related_work_cites} references.\n"
                "- Every citation MUST be directly relevant to the paper's topic.\n"
                "- DO NOT cite papers from unrelated domains (wireless communication, "
                "manufacturing, UAV, etc.).\n"
                "- Prefer well-known, highly-cited papers over obscure ones.\n"
                "- If unsure whether a paper exists or is relevant, DO NOT cite it.\n"
            )
            # tasks/ars_integration_plan.md W1 producer: optional citation
            # locator anchors. Appended to the same citation_instruction
            # channel _write_paper_sections already interpolates 3x — no
            # new prompt-template variable, no prompts.default.yaml change.
            citation_instruction += (
                "\n\nCITATION LOCATOR ANCHORS (optional, use when a source "
                "directly supports a specific empirical or comparative claim):\n"
                "  [[berb-anchor: cite_key | quote | exact short quote from the source]]\n"
                "Rules:\n"
                "- cite_key MUST be one of the keys from AVAILABLE REFERENCES above.\n"
                "- The quote MUST be an exact, short (under 300 characters) span you "
                "believe actually appears in that source — never paraphrase it, "
                "never invent one.\n"
                "- Place the marker immediately after the claim it supports, e.g.:\n"
                "  '...achieves 76.3% accuracy [he2016deep] [[berb-anchor: he2016deep | "
                "quote | achieves 76.3% top-1 accuracy on ImageNet]].'\n"
                "- Only anchor claims you can back with a real quote — do NOT add "
                "this marker to every citation, and do NOT fabricate a quote to use it.\n"
                "- This marker is processed automatically; do not explain it in the text.\n"
            )

    _rw_cfg = config.writing.related_work
    related_work_instruction = (
        _related_work_digest_block(run_dir, candidates_text or "", verified_keys, _rw_cfg)
        if _rw_cfg.grounded and citation_instruction
        else ""
    )

    if llm is not None:
        _pm = prompts or PromptManager()
        topic_constraint = _pm.block("topic_constraint", topic=config.research.topic)

        # --- Section-by-section writing (3 calls) for conference-grade depth ---
        draft = _write_paper_sections(
            llm=llm,
            pm=_pm,
            run_dir=run_dir,
            preamble=preamble,
            topic_constraint=topic_constraint,
            numerical=is_numerical_study(config.research.topic),
            exp_metrics_instruction=exp_metrics_instruction,
            citation_instruction=citation_instruction,
            outline=outline,
            model_name=config.llm.primary_model,
            related_work_instruction=related_work_instruction,
            outline_parts=_pp.call_slices(plan, plan_figures) if plan is not None else None,
            plan_figures=plan_assigns_figures,
        )

        # R7: Strip LLM-generated References section — it often fabricates arXiv IDs.
        import re as _re_r7

        # Each of the three calls may add one, so only the section itself is removed.
        ref_pattern = _re_r7.compile(
            r"^#{1,2}\s*References\b.*?(?=^#{1,2}\s|\Z)", _re_r7.MULTILINE | _re_r7.DOTALL
        )
        if ref_pattern.search(draft):
            draft = ref_pattern.sub("", draft).rstrip()
            logger.info("Stage 17: Stripped LLM-generated References section (R7 fix)")
    else:
        # Build template with real data if available
        results_section = "Template results summary."
        if exp_summary_text:
            exp_summary = _safe_json_loads(exp_summary_text, {})
            if isinstance(exp_summary, dict) and exp_summary.get("metrics_summary"):
                lines = ["Experiment results:"]
                for mk, mv in exp_summary["metrics_summary"].items():
                    if isinstance(mv, dict):
                        lines.append(
                            f"- {mk}: mean={mv.get('mean')}, min={mv.get('min')}, "
                            f"max={mv.get('max')}, n={mv.get('count')}"
                        )
                results_section = "\n".join(lines)

        draft = f"""# Draft Title

## Abstract
Template draft abstract.

## Introduction
Template introduction for {config.research.topic}.

## Related Work
Template related work.

## Method
Template method description.

## Experiments
Template experimental setup.

## Results
{results_section}

## Limitations
Template limitations.

## Conclusion
Template conclusion.

## References
Template references.

Generated: {_utcnow_iso()}
"""

    # tasks/ars_integration_plan.md W1 producer: resolve any berb-anchor
    # pseudo-markers the LLM emitted into real, hash-derived
    # <!--berb-cite...--> markers before the draft is ever written to
    # disk. Must run before this write: paper_draft.md is what stage 23
    # later parses for markers, and what stage 22's strip_markers expects
    # to find and remove before export.
    try:
        draft, _drafted_anchors = _resolve_draft_anchors(draft)
    except Exception:  # noqa: BLE001 - a resolver failure must not block drafting
        logger.debug("Could not resolve draft anchor markers", exc_info=True)
        _drafted_anchors = ()

    (stage_dir / "paper_draft.md").write_text(draft, encoding="utf-8")

    # --- Research Integrity: best-effort claim manifest (Phase 1) ---
    try:
        _build_draft_claim_manifest(draft, run_dir, stage_dir, anchors=_drafted_anchors)
    except Exception:
        logger.debug("Could not build draft claim manifest", exc_info=True)

    # tasks/ars_integration_plan.md W3: advisory uncited-assertion screening.
    # Deterministic, offline, LLM-free — see berb/integrity/uncited.py.
    # Advisory only at this stage; never fails the draft.
    artifacts = ["paper_draft.md"]
    evidence_refs = ["stage-17/paper_draft.md"]
    try:
        _draft_sentences = split_sentences(draft, source_label="paper_draft.md")
        uncited_findings = detect_uncited(_draft_sentences)
        if uncited_findings:
            (stage_dir / "uncited_findings.json").write_text(
                json.dumps([f.to_dict() for f in uncited_findings], indent=2),
                encoding="utf-8",
            )
            artifacts.append("uncited_findings.json")
            evidence_refs.append("stage-17/uncited_findings.json")
            logger.info(
                "Stage 17: %d uncited empirical assertion(s) flagged (advisory)",
                len(uncited_findings),
            )

        # Association-vs-causation overclaim screening. Advisory only —
        # never fails the draft. See berb/integrity/causal_overclaim.py.
        causal_findings = check_causal_overclaim(_draft_sentences)
        if causal_findings:
            (stage_dir / "causal_overclaim_findings.json").write_text(
                json.dumps([f.to_dict() for f in causal_findings], indent=2),
                encoding="utf-8",
            )
            artifacts.append("causal_overclaim_findings.json")
            evidence_refs.append("stage-17/causal_overclaim_findings.json")
            logger.info(
                "Stage 17: %d causal-overclaim sentence(s) flagged (advisory)",
                len(causal_findings),
            )
    except Exception:
        logger.debug("Could not run uncited-assertion/causal-overclaim screening", exc_info=True)

    # Validate draft quality (section balance + bullet density), plus the
    # optional citation-coverage directive (writing.related_work.coverage).
    _coverage = (
        _coverage_directives(run_dir, draft, candidates_text or "", verified_keys, _rw_cfg)
        if _rw_cfg.coverage
        else []
    )
    if config.writing.targeted_citations.enabled:
        _coverage += _targeted_directives(run_dir, draft, verified_keys)
    _validate_draft_quality(
        draft,
        stage_dir=stage_dir,
        extra_directives=_coverage,
        word_targets=_pp.word_targets(plan) if plan is not None else None,
    )

    return StageResult(
        stage=Stage.PAPER_DRAFT,
        status=StageStatus.DONE,
        artifacts=tuple(artifacts),
        evidence_refs=tuple(evidence_refs),
    )


# ---------------------------------------------------------------------------
# Research Integrity: best-effort claim manifest builder (Phase 1)
# ---------------------------------------------------------------------------


def _build_draft_claim_manifest(
    draft: str,
    run_dir: Path,
    stage_dir: Path,
    *,
    anchors: tuple[Anchor, ...] = (),
) -> None:
    """Build and save a best-effort claim manifest from the paper draft.

    Extracts numeric claims and simple comparative / dataset / methodological
    claims deterministically.  Links numeric claims to evidence registry
    records when available.  Writes ``claim_manifest.json`` to *stage_dir*.

    This is intentionally simple — Phase 2+ will add LLM-backed claim
    classification and richer extraction.

    *anchors* (tasks/ars_integration_plan.md W1 producer): locator anchors
    resolved from the draft's ``berb-anchor`` pseudo-markers by
    ``_resolve_draft_anchors``. Each is recorded as its own citation claim
    rather than force-matched onto one of the heuristically extracted
    numeric claims above, which are found independently and have no
    reliable correspondence to where the LLM chose to place an anchor.
    """
    manifest = ClaimManifest(paper_stage="draft")

    # 1. Load evidence registry if available. A3-1 (hardening_plan_2026-08-13.md):
    # _IntegrityRegistry.load() now raises on a present-but-corrupt file rather
    # than silently degrading; this function's own contract is "link evidence
    # when available", so a corrupt registry loses evidence-linking for this
    # draft (as before) but is now logged loudly instead of invisibly.
    try:
        evidence_reg = _IntegrityRegistry.load(run_dir / "evidence_registry.json")
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Claim manifest: evidence registry unreadable, linking skipped: %s", exc)
        evidence_reg = _IntegrityRegistry()
    metric_values = {
        r.value
        for r in evidence_reg.records.values()
        if hasattr(r, "value") and isinstance(r.value, (int, float))
    }

    # 2. Parse sections
    sections = _parse_draft_sections(draft)

    # 3. Extract numeric claims
    _extract_numeric_claims(draft, sections, manifest, metric_values)

    # 4. Extract dataset claims (heuristic: "we use X dataset")
    _extract_dataset_claims(draft, sections, manifest)

    # 4b. Record each producer-emitted locator anchor as its own claim.
    for anchor in anchors:
        manifest.add_claim(
            ClaimRecord(
                claim_id="",
                text=anchor.value,
                claim_type=ClaimType.CITATION,
                verdict=ClaimVerdict.NOT_CHECKED,
                anchors=(anchor,),
            )
        )

    # 5. Save
    manifest.save(stage_dir / "claim_manifest.json")
    logger.info(
        "Draft claim manifest: %d claims (%d supported, %d unsupported)",
        manifest.total_claims,
        manifest.supported_claims,
        manifest.unsupported_claims,
    )


def _parse_draft_sections(text: str) -> dict[str, tuple[int, int]]:
    """Parse markdown section headings.

    Returns ``{section_name: (start_line, end_line)}``.
    """
    sections: dict[str, tuple[int, int]] = {}
    lines = text.split("\n")
    current_section = "(preamble)"
    current_start = 0

    for i, line in enumerate(lines):
        m = re.match(r"^#{1,3}\s+(.+)$", line.strip())
        if m:
            sections[current_section] = (current_start, i - 1)
            current_section = m.group(1).strip()
            current_start = i

    sections[current_section] = (current_start, len(lines) - 1)
    return sections


def _extract_numeric_claims(
    text: str,
    sections: dict[str, tuple[int, int]],
    manifest: ClaimManifest,
    known_values: set,
) -> None:
    """Extract sentences containing numbers as empirical/comparative claims."""
    lines = text.split("\n")
    _section_for_line = _build_line_section_map(sections, len(lines))

    # Simple number pattern (paper numbers, not LaTeX commands)
    _NUM_PATTERN = re.compile(r"(?<![a-zA-Z_\\])(\d+\.?\d*)(?![a-zA-Z_])")

    seen_claims: set[str] = set()

    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith(">"):
            continue
        # Skip lines that are just citations or references
        if stripped.startswith("[") and "]" in stripped[:10]:
            continue

        numbers = _NUM_PATTERN.findall(stripped)
        if not numbers:
            continue

        # Filter out year-like numbers (1900-2100) and very common small ints
        meaningful = [
            n
            for n in numbers
            if not (1900 <= float(n) <= 2100)  # not a year
        ]
        # Also skip lines with only single-digit numbers (indexes, counts)
        if not meaningful:
            continue
        # If the ONLY numbers are <= 5, skip unless comparative language is present
        has_small_only = all(float(n) <= 5.0 for n in meaningful)
        is_comparative = any(w in stripped.lower() for w in _COMPARATIVE_WORDS)
        if has_small_only and not is_comparative:
            continue

        section = _section_for_line[i]
        claim_text = stripped[:200]

        # Deduplicate similar claims
        claim_key = claim_text.lower().strip()
        if claim_key in seen_claims:
            continue
        seen_claims.add(claim_key)

        # Classify and create claim
        claim_type = _classify_numeric_claim(stripped, section)

        # Check known values
        evidence_ids: list[str] = []
        verdict = ClaimVerdict.NOT_CHECKED
        for num_str in meaningful:
            try:
                val = float(num_str)
                if _value_matches_evidence(val, known_values):
                    evidence_ids.append(str(val))
            except ValueError:
                pass

        if len(evidence_ids) == len(meaningful):
            verdict = ClaimVerdict.SUPPORTED
        elif evidence_ids:
            # One known number does not vouch for the others; stage 20 adjudicates these.
            verdict = ClaimVerdict.CANNOT_DETERMINE
        elif claim_type in (ClaimType.EMPIRICAL, ClaimType.COMPARATIVE):
            verdict = ClaimVerdict.UNSUPPORTED

        record = ClaimRecord(
            claim_id="",
            text=claim_text,
            claim_type=claim_type,
            section=section,
            line_number=i + 1,
            evidence_ids=evidence_ids,
            confidence="medium",
            verdict=verdict,
            metadata={"extracted_numbers": meaningful},
        )
        manifest.add_claim(record)


def _classify_numeric_claim(text: str, section: str) -> ClaimType:
    """Simple heuristic classification of numeric claims."""
    text_lower = text.lower()
    section_lower = section.lower()

    # Comparative language
    if any(w in text_lower for w in _COMPARATIVE_WORDS):
        return ClaimType.COMPARATIVE

    # Dataset claims
    if any(w in text_lower for w in ("dataset", "corpus", "collection", "benchmark")):
        return ClaimType.DATASET

    # Results / Experiments sections -> empirical
    if any(s in section_lower for s in ("result", "experiment", "evaluation", "ablation")):
        return ClaimType.EMPIRICAL

    return ClaimType.EMPIRICAL


def _extract_dataset_claims(
    text: str,
    sections: dict[str, tuple[int, int]],
    manifest: ClaimManifest,
) -> None:
    """Extract dataset mentions as dataset-type claims."""
    _DATASET_PAT = re.compile(
        r"(?:we\s+(?:use|employ|adopt|evaluate\s+on|train\s+on|test\s+on)\s+)"
        r"([A-Z][A-Za-z0-9-]+(?:\s+[A-Z][A-Za-z0-9-]+){0,3})"
        r"(?:\s+dataset|\s+benchmark|\s+corpus)?",
        re.IGNORECASE,
    )
    lines = text.split("\n")
    _section_for_line = _build_line_section_map(sections, len(lines))

    for i, line in enumerate(lines):
        for m in _DATASET_PAT.finditer(line):
            ds_name = m.group(1).strip()
            if len(ds_name) < 3:
                continue
            record = ClaimRecord(
                claim_id="",
                text=line.strip()[:200],
                claim_type=ClaimType.DATASET,
                section=_section_for_line[i],
                line_number=i + 1,
                verdict=ClaimVerdict.NOT_CHECKED,
                confidence="low",
                metadata={"dataset_name": ds_name},
            )
            manifest.add_claim(record)


def _build_line_section_map(
    sections: dict[str, tuple[int, int]],
    total_lines: int,
) -> list[str]:
    """Build a per-line section name lookup."""
    section_map = ["(preamble)"] * total_lines
    for sec_name, (start, end) in sections.items():
        for i in range(start, min(end + 1, total_lines)):
            section_map[i] = sec_name
    return section_map


def _value_matches_evidence(
    value: float,
    known_values: set,
    tolerance: float = 0.01,
) -> bool:
    """Check if *value* matches any known evidence value within relative tolerance.

    Consistent with ``VerifiedRegistry.is_verified(tolerance=0.01)``.
    """
    for known in known_values:
        if known == 0.0:
            if abs(value) < 1e-6:
                return True
        elif abs(value - known) / max(abs(known), 1e-9) <= tolerance:
            return True
    return False
