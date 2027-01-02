"""Stage 19 glue for the correction loop (berb/review/consensus.py).

Starts from the decided comments of stage 18, gives the loop its models, evidence and guard, and
writes what came out: the log, and the points that are still open.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from berb.config import RCConfig
from berb.integrity.headline import unsupported_headline_changes
from berb.integrity.revision_guard import added_numbers, conserved_tokens
from berb.llm.client import LLMClient
from berb.llm.cost_tracker import SpendingLimitReachedError, get_cost_tracker
from berb.llm.cross_model import provider_family
from berb.llm.registry import routes_by_stage
from berb.pipeline._helpers import _read_prior_artifact, _safe_json_loads
from berb.pipeline.paper_verifier import unsupported_in_markdown
from berb.pipeline.stage_impls._objections import (
    KEEP_FOR_LATER_STAGES_USD,
    Asker,
    ReplyLog,
    collect_evidence,
    decide_serious,
    read_paper,
)
from berb.pipeline.stage_impls._refinement import bib_keys
from berb.review.consensus import ConsensusResult, LoopState, Reading, Stop, reach_consensus
from berb.review.corrections import Proposal, propose
from berb.review.objections import (
    EvidenceKind,
    Objection,
    Status,
    objection_from_dict,
)

logger = logging.getLogger(__name__)

LOG = "review_log.jsonl"
OPEN_POINTS = "open_points.json"
_REPLIES = "correction_replies.jsonl"
_EDIT_TOKENS = 16_384

_WHY: dict[Stop, str] = {
    Stop.CONVERGED: "Critics of two vendors have read the final text and no serious point is open.",
    Stop.BUDGET: "The money for corrections was used up. This is not agreement.",
    Stop.REVIEWERS_UNAVAILABLE: "Critics of fewer than two vendors have read the final text. "
    "This is not agreement.",
    Stop.NEEDS_PERSON: "What is left needs a person.",
    Stop.STALLED: "The last round changed nothing. This is not agreement.",
    Stop.ROUND_LIMIT: "The set number of rounds is done. This is not agreement.",
}


def corrects(config: RCConfig) -> bool:
    """Whether stage 19 corrects the paper by the decided comments of stage 18."""
    refinement = config.writing.refinement
    return refinement.enabled and refinement.strategy == "objections" and routes_by_stage(config)


def will_answer(stage_dir: Path, config: RCConfig) -> bool:
    """Whether the comments in *stage_dir* are what stage 19 works from, so no other is needed."""
    path = stage_dir / "objections.json"
    return (
        corrects(config)
        and path.is_file()
        and bool(json.loads(path.read_text(encoding="utf-8"))["answered"])
    )


def _wishes(
    draft: str, run_dir: Path, config: RCConfig, directives: Sequence[str], known: str
) -> dict[str, str]:
    """What code found wrong with the draft, in words for the author."""
    numbers = unsupported_in_markdown(
        draft, run_dir, metric_direction=config.experiment.metric_direction
    )
    lines = draft.split("\n")
    found = [
        *directives,
        *(
            f'The abstract claims "{claim}", but no table supports it. Recompute it from the table '
            "wherever the paper states it, or remove it."
            for claim in unsupported_headline_changes(draft)
        ),
        *(
            f"No measured result matches the number {u.value:g} in the line below. If it is a "
            "result, put the measured value of the same quantity there or remove the claim. If it "
            "is a parameter, a constant or a limit that was fixed before the results, change "
            f"nothing: {lines[u.line_number - 1]}"
            for u in numbers
            if added_numbers("", f"{u.value:g}", known)
        ),
    ]
    return {f"code-{i}": text for i, text in enumerate(dict.fromkeys(found), start=1)}


def _start(report: Mapping[str, Any], draft: str, wishes: Mapping[str, str]) -> LoopState:
    same_text = report["paper_sha256"] == hashlib.sha256(draft.encode()).hexdigest()
    if not same_text:
        raise ValueError("the comments of stage 18 are about another text")
    return LoopState(
        paper=draft,
        objections=tuple(objection_from_dict(o) for o in report["objections"]),
        readers=frozenset(provider_family(m) for m in report["answered"].values()),
        wishes=wishes,
    )


def _quotes(answers: Sequence[Mapping[str, Any]]) -> str:
    return "; ".join(a["quote"] for a in answers if a.get("verified") and a.get("quote"))


def run_correction_loop(
    *,
    draft: str,
    run_dir: Path,
    stage_dir: Path,
    llm: LLMClient,
    config: RCConfig,
    directives: Sequence[str] = (),
) -> str | None:
    """The corrected paper, or None if the loop cannot start: the caller then works as usual."""
    report = _safe_json_loads(_read_prior_artifact(run_dir, "objections.json") or "", {})
    if not isinstance(report, dict) or not report.get("answered"):
        logger.warning("Stage 19: no comments of stage 18; the paper is revised as usual")
        return None
    try:
        result = _run(draft, report, run_dir, stage_dir, llm, config, directives)
    except SpendingLimitReachedError:
        raise
    except Exception:  # noqa: BLE001 - the usual revision still runs
        logger.warning("Stage 19: the correction loop failed", exc_info=True)
        return None
    write_open_points(stage_dir, result)
    logger.info("Stage 19: %s after %d round(s)", result.stop.value, result.state.round)
    return result.state.paper


def _run(
    draft: str,
    report: Mapping[str, Any],
    run_dir: Path,
    stage_dir: Path,
    llm: LLMClient,
    config: RCConfig,
    directives: Sequence[str],
) -> ConsensusResult:
    refinement = config.writing.refinement
    evidence = collect_evidence(run_dir, draft)
    asker = Asker(
        llm,
        config,
        KEEP_FOR_LATER_STAGES_USD,
        stop_at_usd=get_cost_tracker().total_usd() + refinement.max_cost_usd,
        log=ReplyLog.open(stage_dir / _REPLIES),
    )
    quotes = {o["id"]: _quotes(o.get("answers") or ()) for o in report["objections"]}
    known_keys = bib_keys(run_dir)
    known = "\n".join([evidence.results, *evidence.program.values()])

    def unsupported(paper: str) -> int:
        return len(
            unsupported_in_markdown(
                paper, run_dir, metric_direction=config.experiment.metric_direction
            )
        )

    def guard(before: str, after: str, objection: Objection | None) -> str:
        # Only a comment on a citation may cost the paper that citation.
        may_go = (
            {objection.cite_key} if objection and objection.kind is EvidenceKind.SOURCE else {""}
        )
        lost = [
            f.locator
            for f in conserved_tokens(before, after, known_keys=known_keys or None)
            if f.message.startswith("citation key") and f.locator not in may_go
        ]
        if lost:
            return f"it lost the citation {', '.join(lost)}"
        quote = quotes.get(objection.id, "") if objection else ""
        if added := added_numbers(before, after, f"{known}\n{quote}"):
            return f"nothing supports the new number {', '.join(added)}"
        if unsupported(after) > unsupported(before):
            return "it states a number that was not measured"
        return ""

    def propose_all(state: LoopState, minor: Sequence[Objection]) -> Mapping[str, Proposal]:
        return propose(
            state.paper,
            evidence.results,
            asker.ask("writing", _EDIT_TOKENS, whole=True),
            confirmed=state.to_answer,
            minor=minor,
            wishes=state.wishes,
            evidence=quotes,
            refused=state.refused,
        )

    answered: dict[str, str] = {}

    def read(state: LoopState) -> Reading:
        now = dataclasses.replace(evidence, paper=state.paper)
        settled = [o for o in state.objections if o.status in (Status.RESOLVED, Status.REJECTED)]
        panel, raised = read_paper(now, asker, settled)
        answered.clear()
        answered.update(panel.answered)
        return Reading(panel.vendors, tuple(raised))

    def check(paper: str, new: Sequence[Objection]) -> Sequence[Objection]:
        now = dataclasses.replace(evidence, paper=paper)
        decided, answers = decide_serious(new, now, asker, answered)
        quotes.update(
            {k: _quotes([dataclasses.asdict(a) for a in found]) for k, found in answers.items()}
        )
        return decided

    log = stage_dir / LOG
    log.write_text("", encoding="utf-8")

    def record(event: dict[str, Any]) -> None:
        with log.open("a", encoding="utf-8") as file:
            file.write(json.dumps(event, ensure_ascii=False) + "\n")

    return reach_consensus(
        _start(report, draft, _wishes(draft, run_dir, config, directives, known)),
        propose=propose_all,
        guard=guard,
        read=read,
        check=check,
        has_money=lambda: not asker.refused,
        record=record,
        max_rounds=refinement.max_rounds,
    )


def write_open_points(stage_dir: Path, result: ConsensusResult) -> None:
    """Why the loop ended and what is left, for the person and for the gate of stage 20."""
    state = result.state
    points = [
        {
            "id": o.id,
            "status": o.status.value,
            "claim": o.claim,
            "passage": o.passage,
            "why": state.for_person.get(o.id) or state.refused.get(o.id) or "",
        }
        for o in state.open
    ]
    (stage_dir / OPEN_POINTS).write_text(
        json.dumps(
            {"stop": result.stop.value, "rounds": state.round, "open": points},
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    lines = ["# Open points", "", _WHY[result.stop], f"Rounds: {state.round}."]
    for point in points:
        lines += ["", f"## {point['claim']}", "", f"> {' '.join(point['passage'].split())}", ""]
        lines.append(f"Status: {point['status']}." + (f" {point['why']}" if point["why"] else ""))
    (stage_dir / "open_points.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def note_late_change(stage_dir: Path) -> None:
    """Say that the text changed after the critics had read it."""
    path = stage_dir / "open_points.md"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "\nNumbers without a measured result were corrected after the last reading.\n",
        encoding="utf-8",
    )
