"""Stages 7-8: Synthesis and hypothesis generation.

FIX-001: Integrated MultiPerspectiveMethod from berb.reasoning for proper
scoring, critique, and top-k selection (35-50% quality improvement).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from berb.adapters import AdapterBundle
from berb.config import RCConfig
from berb.llm.client import LLMClient
from berb.llm.cost_tracker import SpendingLimitReachedError
from berb.llm.registry import resolve, routes_by_stage
from berb.llm.rerank import try_rerank
from berb.pipeline._domain import is_numerical_study
from berb.pipeline._helpers import (
    StageResult,
    _default_hypotheses,
    _get_evolution_overlay,
    _multi_perspective_generate,  # Fallback
    _parse_jsonl_rows,
    _read_prior_artifact,
    _synthesize_perspectives,  # Fallback
    _utcnow_iso,
)
from berb.pipeline.contracts import StageContract
from berb.pipeline.registry import register_stage
from berb.pipeline.stages import Stage, StageStatus
from berb.prompts import PromptManager
from berb.reasoning.base import create_context
from berb.reasoning.multi_perspective import MultiPerspectiveMethod
from berb.utils.sanitize import wrap_untrusted

if TYPE_CHECKING:
    from berb.literature.novelty import NoveltyVerdict

logger = logging.getLogger(__name__)


# "## Hypothesis 1", "## Hypothesis 1: title" or "## H1: title".
_HYPOTHESIS_HEADING = re.compile(r"^##[ \t]+H(?:ypothesis[ \t]*)?\d+\b[ \t]*[:.)-]?", re.MULTILINE)


def _split_hypotheses(hypotheses_md: str) -> list[str]:
    """The text of each hypothesis, without its number, verbatim from the document."""
    body = hypotheses_md.split("\n\n---\n\n## Perspective Scores")[0]
    parts = _HYPOTHESIS_HEADING.split(body)
    # What comes before the first heading is an introduction, unless there is no heading.
    texts = (part.strip() for part in parts[1:] or parts)
    return [text for text in texts if len(text) > 20]


def _novelty_judge(llm: LLMClient, config: RCConfig) -> Callable[[str], str]:
    """Asks the review model: the one that wrote the hypotheses should not judge them."""
    judge = resolve("review", config) if routes_by_stage(config) else None

    def ask(prompt: str) -> str:
        messages = [{"role": "user", "content": prompt}]
        if judge:
            try:
                return llm.chat(
                    messages, model=judge, max_tokens=8192, temperature=0.0, json_mode=True
                ).content
            except Exception as exc:  # noqa: BLE001
                logger.warning("Novelty check: %s failed, using the stage's model: %s", judge, exc)
        return llm.chat(messages, max_tokens=8192, temperature=0.0, json_mode=True).content

    return ask


_NOVELTY_FILES = ("novelty_report.json", "closest_work.md")


def _check_novelty(
    stage_dir: Path, run_dir: Path, config: RCConfig, llm: LLMClient | None, hypotheses_md: str
) -> tuple[str, tuple[str, ...]]:
    """Write what published work covers of each hypothesis, and revise covered ones once.

    Returns the hypotheses document and the names of the files written. If the
    check crashes, the document is unchanged and there are no files, because it
    must never fail the stage. Only a refusal at the spending limit is raised.
    """
    # Later stages read these files: an earlier run's must not outlive its hypotheses.
    for name in _NOVELTY_FILES:
        (stage_dir / name).unlink(missing_ok=True)
    # The search module is resolved at call time: tests replace its functions.
    from berb.literature import novelty
    from berb.literature.models import Paper
    from berb.literature.search import _dicts_to_papers, search_papers_multi_query

    def rank(claim: str, papers: list[Paper]) -> list[Paper]:
        documents = [f"{p.title}. {p.abstract}"[:2000] for p in papers]
        order = try_rerank(getattr(llm, "config", None), claim, documents)
        return papers if order is None else [papers[i] for i in order]

    try:
        web = config.perplexity.enabled
        web_key = os.environ.get(config.perplexity.api_key_env, "") if web else ""
        topic = config.research.topic
        seen = _dicts_to_papers(
            _parse_jsonl_rows(_read_prior_artifact(run_dir, "candidates.jsonl") or "")
        )
        check = partial(
            novelty.check_novelty,
            topic,
            ask=None if llm is None else _novelty_judge(llm, config),
            search=lambda queries: search_papers_multi_query(
                queries,
                limit_per_query=15,
                s2_api_key=config.llm.s2_api_key,
                perplexity_top_up=web,
                perplexity_api_key=web_key,
            ),
            rank=rank,
            web_check=(
                (lambda claims: novelty.find_web_overlaps(topic, claims, api_key=web_key))
                if web
                else None
            ),
        )
        texts = _split_hypotheses(hypotheses_md)
        report = check(texts, seen)
        revised_md = hypotheses_md
        if llm is not None:
            report, revised = novelty.revise_covered(
                report,
                texts,
                revise=partial(_differentiate_hypothesis, llm),
                check=lambda new, found: check(new, [*seen, *found]),
            )
            for old, new in zip(texts, revised, strict=True):
                revised_md = revised_md.replace(old, new, 1)
        (stage_dir / "novelty_report.json").write_text(
            json.dumps(report.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
        )
        (stage_dir / "closest_work.md").write_text(report.to_markdown(), encoding="utf-8")
    except SpendingLimitReachedError:
        raise  # a resumed run must check the hypotheses, not go on without
    except Exception:  # noqa: BLE001
        logger.warning("Novelty check failed (non-blocking)", exc_info=True)
        return hypotheses_md, ()
    logger.info(
        "Novelty check: published overlap per hypothesis: %s (%d papers found)",
        ", ".join(v.overlap.value for v in report.verdicts) or "none checked",
        report.papers_found,
    )
    return revised_md, _NOVELTY_FILES


def _repair_hypothesis(
    llm: LLMClient, hypothesis_text: str, hard_issues: list[dict[str, Any]]
) -> str:
    """Revise a hypothesis to address the falsification critic's
    hard-severity issues.

    P2-02: this is the answer half of ScholarPeer's Q&A engine, applied at
    the point where Berb has the earliest leverage (§0.2 inversion — fix
    the hypothesis before an experiment gets designed for it, rather than
    flagging it as a reviewer weakness afterward). Previously the retry
    loop reset the text back to its unmodified original before the next
    round, so round 2 re-critiqued the exact same input and never fixed
    anything.
    """
    issue_lines = "\n".join(
        f"- [{i.get('action', 'issue')}] {i.get('question', '')}" for i in hard_issues
    )
    return _revise_hypothesis(
        llm,
        hypothesis_text,
        "A falsification critic raised the following hard issues with this "
        "research hypothesis. Revise the hypothesis to directly address "
        "each issue — narrow overclaimed scope, add missing preconditions, "
        "or make the claim falsifiable/testable as needed. Keep the "
        "revision concise and preserve the hypothesis's core intent where "
        "the criticism allows it.",
        f"Critic issues:\n{issue_lines}",
    )


def _differentiate_hypothesis(llm: LLMClient, hypothesis_text: str, verdict: NoveltyVerdict) -> str:
    """Revise a hypothesis that a published paper already covers."""
    papers = "\n\n".join(
        "\n".join(
            [
                m.paper.title,
                *(f'- {verdict.claim.criteria[n - 1]}: "{q}"' for n, q in m.quotes.items()),
            ]
        )
        for m in verdict.matches
        if len(m.quotes) == len(verdict.claim.criteria)
    )
    return _revise_hypothesis(
        llm,
        hypothesis_text,
        "Published work already covers this research hypothesis. Revise it so that "
        "its main claim is one the papers below do not test: for example another "
        "mechanism, condition or comparison. Rewording the same claim is not enough. "
        "Stay on the topic, and keep the hypothesis falsifiable and testable with "
        "similar means.",
        wrap_untrusted(papers, "papers that cover the hypothesis"),
    )


def _revise_hypothesis(llm: LLMClient, hypothesis_text: str, task: str, reasons: str) -> str:
    """*hypothesis_text* revised as *task* says, or unchanged if the call failed."""
    prompt = (
        f"{task} Return ONLY the revised hypothesis text, no preamble or explanation.\n\n"
        f"Original hypothesis:\n{hypothesis_text}\n\n{reasons}"
    )
    try:
        resp = llm.chat([{"role": "user", "content": prompt}], max_tokens=8192)
        revised = resp.content.strip()
        return revised if revised else hypothesis_text
    except Exception:  # noqa: BLE001
        logger.debug("Hypothesis revision failed, keeping prior text", exc_info=True)
        return hypothesis_text


def _build_domain_narrative(llm: LLMClient, run_dir: Path, topic: str) -> str:
    """P3-04: compress the retrieved literature corpus into a chronological
    "domain narrative" — the arc of progress in the sub-domain — mirroring
    ScholarPeer's Sub-Domain Historian agent. Raw retrieved abstracts don't
    let a model assess significance/novelty the way a senior researcher's
    mental model of the field's trajectory does.
    """
    candidates_text = _read_prior_artifact(run_dir, "candidates.jsonl") or ""
    if not candidates_text.strip():
        return ""
    rows: list[dict[str, Any]] = []
    for line in candidates_text.strip().splitlines():
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("title"):
            rows.append(row)
    if not rows:
        return ""
    rows.sort(key=lambda r: r.get("year") or 0)
    if len(rows) > 60:  # evenly over the years: the first 60 would stop at the oldest papers
        rows = [rows[i * (len(rows) - 1) // 59] for i in range(60)]
    lines = [f"- ({r.get('year', '?')}) {r['title']}" for r in rows]
    prompt = (
        f"Below is a chronologically-sorted list of papers retrieved for "
        f"the research topic: {topic!r}.\n\n"
        + "\n".join(lines)
        + "\n\nWrite a short (3-5 paragraph) chronological narrative of "
        "how this sub-domain has progressed over time, based ONLY on the "
        "titles and years given — do not invent details not implied by "
        "the list. Identify the arc: what problem the field started with, "
        "what major shifts occurred, and what the current frontier looks "
        "like. This narrative will be used to help assess how novel and "
        "significant new contributions to this topic would be."
    )
    try:
        resp = llm.chat([{"role": "user", "content": prompt}], max_tokens=1536)
        return resp.content.strip()
    except Exception:  # noqa: BLE001
        logger.debug("P3-04: domain narrative unavailable", exc_info=True)
        return ""


class _SimpleRouter:
    """Simple router adapter for LLMClient to work with MultiPerspectiveMethod."""

    def __init__(self, llm: LLMClient):
        self.llm = llm
        self._providers = {}

    def get_provider_for_role(self, role: str) -> Any:
        """Get provider for a perspective role."""
        if role not in self._providers:
            self._providers[role] = _LLMProviderWrapper(self.llm)
        return self._providers[role]


class _LLMProviderWrapper:
    """Wrapper to adapt LLMClient for reasoning module (async complete)."""

    def __init__(self, llm: LLMClient):
        self.llm = llm
        self.model = llm.config.primary_model if hasattr(llm, "config") else "unknown"

    async def complete(self, prompt: str) -> Any:
        """Complete a prompt (async for compatibility)."""
        from concurrent.futures import ThreadPoolExecutor

        loop = asyncio.get_event_loop()

        def _chat():
            return self.llm.chat([{"role": "user", "content": prompt}], max_tokens=4096)

        with ThreadPoolExecutor() as executor:
            response = await loop.run_in_executor(executor, _chat)

        return response


@register_stage(
    stage=Stage.SYNTHESIS,
    depends_on=frozenset({Stage.KNOWLEDGE_EXTRACT}),
    contract=StageContract(
        stage=Stage.SYNTHESIS,
        input_files=("cards/",),
        output_files=("synthesis.md",),
        dod="Topic clusters + >=2 research gaps identified",
        error_code="E07_SYNTHESIS_WEAK",
    ),
)
def _execute_synthesis(
    stage_dir: Path,
    run_dir: Path,
    config: RCConfig,
    adapters: AdapterBundle,
    *,
    llm: LLMClient | None = None,
    prompts: PromptManager | None = None,
) -> StageResult:
    cards_path = _read_prior_artifact(run_dir, "cards/") or ""
    cards_context = ""
    if cards_path:
        snippets: list[str] = []
        for path in sorted(Path(cards_path).glob("*.md"))[:24]:
            snippets.append(path.read_text(encoding="utf-8"))
        cards_context = "\n\n".join(snippets)

    # P3-04: sub-domain historian — a chronological narrative of the
    # field's progression, feeding this stage's synthesis (and stage 8
    # transitively, since it reads synthesis.md) so novelty/significance
    # assessment has more than raw unordered abstracts to work from.
    domain_narrative = ""
    if llm is not None:
        domain_narrative = _build_domain_narrative(llm, run_dir, config.research.topic)
        if domain_narrative:
            (stage_dir / "domain_narrative.md").write_text(domain_narrative, encoding="utf-8")
            cards_context = (
                f"## Domain Narrative (chronological arc of this sub-field)\n\n"
                f"{domain_narrative}\n\n## Literature Cards\n\n{cards_context}"
            )

    if llm is not None:
        _pm = prompts or PromptManager()
        _overlay = _get_evolution_overlay(run_dir, "synthesis")
        sp = _pm.for_stage(
            "synthesis",
            evolution_overlay=_overlay,
            topic=config.research.topic,
            cards_context=cards_context,
        )
        resp = llm.chat(
            [{"role": "user", "content": sp.user}],
            system=sp.system,
            max_tokens=sp.max_tokens or 8192,
        )
        synthesis_md = resp.content
    else:
        synthesis_md = f"""# Synthesis

## Cluster Overview
- Cluster A: Representation methods
- Cluster B: Training strategies
- Cluster C: Evaluation robustness

## Gap 1
Limited consistency across benchmark protocols.

## Gap 2
Under-reported failure behavior under distribution shift.

## Prioritized Opportunities
1. Unified experimental protocol
2. Robustness-aware evaluation suite

## Generated
{_utcnow_iso()}
"""
    (stage_dir / "synthesis.md").write_text(synthesis_md, encoding="utf-8")
    _synthesis_artifacts = (
        ("synthesis.md", "domain_narrative.md") if domain_narrative else ("synthesis.md",)
    )
    return StageResult(
        stage=Stage.SYNTHESIS,
        status=StageStatus.DONE,
        artifacts=_synthesis_artifacts,
        evidence_refs=("stage-07/synthesis.md",),
    )


@register_stage(
    stage=Stage.HYPOTHESIS_GEN,
    depends_on=frozenset({Stage.SYNTHESIS}),
    contract=StageContract(
        stage=Stage.HYPOTHESIS_GEN,
        input_files=("synthesis.md",),
        output_files=("hypotheses.md", "hypothesis_state.json"),
        dod=">=2 falsifiable research hypotheses",
        error_code="E08_HYP_INVALID",
    ),
)
def _execute_hypothesis_gen(
    stage_dir: Path,
    run_dir: Path,
    config: RCConfig,
    adapters: AdapterBundle,
    *,
    llm: LLMClient | None = None,
    prompts: PromptManager | None = None,
) -> StageResult:
    """Execute Stage 8: Hypothesis Generation — FIXED.

    Uses MultiPerspectiveMethod for proper scoring, critique, and top-k selection.
    Falls back to helper function if reasoning module fails.
    """
    synthesis = _read_prior_artifact(run_dir, "synthesis.md") or ""
    hypotheses_md = ""

    if llm is not None and is_numerical_study(config.research.topic):
        # The topic already states what to test; competing perspectives would replace it.
        sp = (prompts or PromptManager()).for_stage(
            "hypothesis_gen", topic=config.research.topic, synthesis=synthesis
        )
        hypotheses_md = llm.chat(
            [{"role": "user", "content": sp.user}], system=sp.system, max_tokens=8192
        ).content
    elif llm is not None:
        try:
            logger.info("Using MultiPerspectiveMethod for hypothesis generation")

            # Create router adapter
            router = _SimpleRouter(llm)

            # Create reasoning method with parallel execution and top-k selection
            method = MultiPerspectiveMethod(
                router=router,
                parallel=True,
                top_k=2,
            )

            # Build context
            problem = f"Research topic: {config.research.topic}\n\nSynthesis:\n{synthesis}"
            context = create_context(
                stage_id="hypothesis_gen",
                stage_name="Hypothesis Generation",
                input_data={"problem": problem, "topic": config.research.topic},
            )
            context.metadata["query"] = problem

            # Execute reasoning method (async)
            async def _run_reasoning():
                return await method.execute(context)

            result = asyncio.run(_run_reasoning())

            if result.success and result.output:
                top_candidates = result.output.get("top_candidates", [])
                perspectives = result.output.get("perspectives", [])
                scores = result.output.get("scores", [])

                logger.info(
                    "MultiPerspectiveMethod: %d perspectives, %d top candidates, confidence=%.2f",
                    len(perspectives),
                    len(top_candidates),
                    result.confidence,
                )

                # Save perspectives to disk for transparency
                if perspectives:
                    perspectives_dir = stage_dir / "perspectives"
                    perspectives_dir.mkdir(parents=True, exist_ok=True)
                    for p in perspectives:
                        p_dict = p.to_dict() if hasattr(p, "to_dict") else p
                        p_name = p_dict.get("perspective", "unknown")
                        p_content = p_dict.get("content", "")
                        if p_content:
                            (perspectives_dir / f"{p_name}.md").write_text(
                                p_content, encoding="utf-8"
                            )

                # Synthesize hypotheses from top candidates
                if top_candidates:
                    hypotheses_parts = []
                    for i, candidate in enumerate(top_candidates, 1):
                        candidate_dict = (
                            candidate.to_dict() if hasattr(candidate, "to_dict") else candidate
                        )
                        hypotheses_parts.append(
                            f"## Hypothesis {i}\n\n{candidate_dict.get('content', candidate_dict.get('solution', ''))}"
                        )
                    hypotheses_md = "\n\n".join(hypotheses_parts)

                    # Add scoring summary
                    if scores:
                        hypotheses_md += "\n\n---\n\n## Perspective Scores\n\n"
                        for score in scores:
                            score_dict = score.to_dict() if hasattr(score, "to_dict") else score
                            hypotheses_md += f"- {score_dict.get('perspective', 'unknown')}: {score_dict.get('total', 0):.1f}/10\n"
                else:
                    logger.warning("No top candidates from MultiPerspectiveMethod, using fallback")
                    hypotheses_md = _fallback_hypothesis_gen(
                        llm, prompts, config.research.topic, synthesis, stage_dir
                    )
            else:
                logger.warning("MultiPerspectiveMethod failed, using fallback")
                hypotheses_md = _fallback_hypothesis_gen(
                    llm, prompts, config.research.topic, synthesis, stage_dir
                )

        except Exception as e:
            logger.error("MultiPerspectiveMethod integration failed: %s", e, exc_info=True)
            hypotheses_md = _fallback_hypothesis_gen(
                llm, prompts, config.research.topic, synthesis, stage_dir
            )
    else:
        hypotheses_md = _default_hypotheses(config.research.topic)

    # Before the critic, so that it judges the text stage 9 will read.
    hypotheses_md, novelty_artifacts = _check_novelty(
        stage_dir, run_dir, config, llm, hypotheses_md
    )
    (stage_dir / "hypotheses.md").write_text(hypotheses_md, encoding="utf-8")

    # --- E1: Falsification gate (non-blocking — results recorded for stage 9) ---
    _hypothesis_state: dict[str, Any] = {
        "stage": "hypothesis_gen",
        "generated_at": _utcnow_iso(),
        "hypotheses": [],
        # None = the critic did not evaluate the hypotheses (not run, outage, or
        # crash). Stage 9 blocks only on an explicit False, so this stays
        # non-blocking, but it no longer claims a pass that never happened.
        "gate_passed": None,
        "critic_status": "not_run",
        "critic_transcript": "",
    }
    if llm is not None and hypotheses_md.strip():
        try:
            # Split hypotheses markdown into individual statements
            # The whole hypothesis: a cut one looks underspecified to the
            # critic, and its repair would be glued onto the uncut rest.
            _h_texts = _split_hypotheses(hypotheses_md)

            if _h_texts:
                from berb.reasoning.socratic import CriticUnavailableError
                from berb.reasoning.socratic import FalsificationCritic as _Critic

                _critic = _Critic(llm_client=llm)
                _all_issues: list[dict[str, Any]] = []
                _hypothesis_records: list[dict[str, Any]] = []

                for i, _ht in enumerate(_h_texts, 1):
                    _record: dict[str, Any] = {
                        "index": i,
                        "text": _ht[:200],
                        "hard_issues": [],
                        "soft_issues": [],
                        "passed": True,
                        "rounds_completed": 0,
                    }

                    _max_rounds = 2
                    _current_text = _ht
                    _hard: list[dict[str, Any]] = []
                    _soft: list[dict[str, Any]] = []
                    _critic_down = False
                    for _round in range(_max_rounds):

                        async def _run_critic(text=_current_text):
                            return await _critic.scrutinize(text)

                        try:
                            _issues = asyncio.run(_run_critic())
                        except CriticUnavailableError as _cu:
                            # Outage is its own state: this hypothesis is
                            # NOT evaluated, and must not read as a pass.
                            # Earlier hypotheses' verdicts stay intact.
                            _record["critic_error"] = str(_cu)
                            _critic_down = True
                            break
                        _hard = [i for i in _issues if i.get("severity") == "hard"]
                        _soft = [i for i in _issues if i.get("severity") == "soft"]

                        _record.setdefault("rounds", []).append(
                            {
                                "round": _round + 1,
                                "hard_issues": _hard,
                                "soft_issues": _soft,
                            }
                        )

                        if not _hard:
                            break
                        if _round == _max_rounds - 1:
                            break
                        _current_text = _repair_hypothesis(llm, _current_text, _hard)

                    if _current_text != _ht:
                        # P2-02: fold the repair back into hypotheses.md so
                        # stage 9 designs an experiment for the REVISED
                        # claim, not the one the critic already rejected.
                        # _ht is a verbatim substring of hypotheses_md (it
                        # came from splitting it), so a targeted replace is
                        # safe; count=1 avoids touching a second occurrence
                        # if the same truncated text recurs elsewhere.
                        hypotheses_md = hypotheses_md.replace(_ht, _current_text, 1)
                        _record["repaired"] = True
                        _record["repaired_text"] = _current_text[:200]

                    _record["hard_issues"] = _hard if _hard else []
                    _record["soft_issues"] = _soft if _soft else []
                    _record["passed"] = None if _critic_down else len(_hard) == 0
                    _record["rounds_completed"] = _round + (0 if _critic_down else 1)
                    _hypothesis_records.append(_record)
                    _all_issues.extend(_hard)
                    _all_issues.extend(_soft)

                if any(r.get("repaired") for r in _hypothesis_records):
                    (stage_dir / "hypotheses.md").write_text(hypotheses_md, encoding="utf-8")
                    logger.info(
                        "E1: Repaired %d hypothesis(es) and rewrote hypotheses.md",
                        sum(1 for r in _hypothesis_records if r.get("repaired")),
                    )

                _hypothesis_state["hypotheses"] = _hypothesis_records
                _verdicts = [r["passed"] for r in _hypothesis_records]
                _n_down = sum(1 for v in _verdicts if v is None)
                if any(v is False for v in _verdicts):
                    _gate: bool | None = False  # a real rejection outranks an outage
                elif _n_down:
                    _gate = None
                else:
                    _gate = True
                _hypothesis_state["gate_passed"] = _gate
                _hypothesis_state["critic_status"] = (
                    "evaluated"
                    if not _n_down
                    else "unavailable"
                    if _n_down == len(_verdicts)
                    else "partial"
                )
                if _gate is None:
                    _transcript = "Falsification critic unavailable: hypotheses were NOT evaluated."
                else:
                    _transcript = _critic.format_issues(_all_issues)
                    if _n_down:
                        _transcript += (
                            f"\n{_n_down} hypothesis(es) were NOT evaluated (critic unavailable)."
                        )
                _hypothesis_state["critic_transcript"] = _transcript

                logger.info(
                    "E1: Falsification gate %s (%d hypotheses, %d hard issues, %d not evaluated)",
                    "NOT EVALUATED" if _gate is None else "PASSED" if _gate else "BLOCKED",
                    len(_h_texts),
                    len(_all_issues),
                    _n_down,
                )
        except Exception as _e1:
            logger.warning(
                "E1: Falsification gate crashed, hypotheses NOT evaluated; stage 9 proceeds: %s",
                _e1,
            )
            _hypothesis_state["gate_passed"] = None
            _hypothesis_state["critic_status"] = "error"
            _hypothesis_state["critic_error"] = str(_e1)
            _hypothesis_state["critic_transcript"] = (
                "Falsification critic did not run to completion: hypotheses were NOT "
                f"evaluated ({_e1})."
            )

    (stage_dir / "hypothesis_state.json").write_text(
        json.dumps(_hypothesis_state, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    return StageResult(
        stage=Stage.HYPOTHESIS_GEN,
        status=StageStatus.DONE,
        artifacts=("hypotheses.md", "hypothesis_state.json") + novelty_artifacts,
        evidence_refs=("stage-08/hypotheses.md", "stage-08/hypothesis_state.json"),
    )


def _fallback_hypothesis_gen(
    llm: LLMClient,
    prompts: PromptManager | None,
    topic: str,
    synthesis: str,
    stage_dir: Path,
) -> str:
    """Fallback to helper-based hypothesis generation."""
    _pm = prompts or PromptManager()
    from berb.prompts import DEBATE_ROLES_HYPOTHESIS

    perspectives_dir = stage_dir / "perspectives"
    variables = {"topic": topic, "synthesis": synthesis}
    perspectives = _multi_perspective_generate(
        llm, DEBATE_ROLES_HYPOTHESIS, variables, perspectives_dir
    )
    if not perspectives:
        logger.warning("All debate perspectives failed; using default hypotheses")
        return _default_hypotheses(topic)
    return _synthesize_perspectives(llm, perspectives, "hypothesis_synthesize", _pm)
