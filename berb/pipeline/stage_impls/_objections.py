"""Stage 18 glue for the review by several models (berb/review/objections.py).

Gathers the evidence of a run, seats the critics, has every serious comment checked by someone who
did not raise it, and writes what came out. It reports only: nothing here changes the paper.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from berb.config import RCConfig
from berb.experiment.julia import read_sources
from berb.experiment.sandbox import statements_block
from berb.llm.client import _REASONING_HEADROOM, LLMClient
from berb.llm.cost_tracker import SpendingLimitReachedError, get_cost_tracker
from berb.llm.cross_model import provider_family
from berb.llm.registry import TASK_PROFILES, resolve, routes_by_stage
from berb.pipeline._helpers import _chat_with_prompt, _read_prior_artifact, _safe_json_loads
from berb.review.blind_check import Check, Values, ask_blind, check_number, decide
from berb.review.objections import (
    Answer,
    EvidenceKind,
    Objection,
    ObjectionSeverity,
    Status,
    merged,
)
from berb.review.panel import Ask, PanelResult, Reply, Seat, convene
from berb.review.support import check_citations

logger = logging.getLogger(__name__)

# The first trial, with three critics: everything that "review" found, one of these two found too.
CRITICS = ("review_second", "review_third")
SEATS = (*CRITICS, "review")
"""Who may decide a comment. "review" decides what both critics raised."""

_CITATIONS = "literature"

# What stages 19 to 23 cost in the first full run ($2.12), with some room.
KEEP_FOR_LATER_STAGES_USD = 2.5

_CRITIC_TOKENS = 16_384
_CHECK_TOKENS = 4_096
_PROGRAM_CHARS = 48_000


@dataclass(frozen=True)
class Evidence:
    """What a run knows, in the form the reviewers get it."""

    paper: str
    results: str
    values: Values
    program: Mapping[str, str]
    sources: Mapping[str, str]

    def for_critics(self) -> str:
        return f"{self.results}\n\n{_program_text(self.program, self.paper)}"

    def deciding(self, objection: Objection) -> str:
        """What can decide *objection*; empty if nothing at hand can."""
        if objection.kind is EvidenceKind.SOURCE:
            return self.sources.get(objection.cite_key, "")
        if objection.kind is EvidenceKind.PROGRAM:
            wanted = f"{objection.claim} {objection.question}"
            return f"{_program_text(self.program, wanted)}\n\n{self.results}"
        # Without the passage, or the paper's own claim would be the proof of itself.
        rest = self.paper.replace(objection.passage, "[this passage is in question]")
        return f"{self.results}\n\n## The rest of the paper\n{rest}"


def _program_text(program: Mapping[str, str], wanted: str) -> str:
    """The files that share most words with *wanted*, up to a fixed length."""
    words = set(re.findall(r"[a-z]{4,}", wanted.lower()))
    shared = {
        name: len(words & set(re.findall(r"[a-z]{4,}", code.lower())))
        for name, code in program.items()
    }
    text = ""
    for name in sorted(program, key=lambda n: -shared[n]):
        room = _PROGRAM_CHARS - len(text)
        if room <= 0:
            break
        cut = "\n[the file goes on]" if len(program[name]) > room else ""
        text += f"\n### {name}\n{program[name][:room]}{cut}\n"
    return f"## The program\n{text}" if text else ""


def _numbers(metrics: object) -> dict[str, float]:
    if not isinstance(metrics, dict):
        return {}
    return {
        str(k): float(v)
        for k, v in metrics.items()
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    }


def collect_evidence(run_dir: Path, paper: str) -> Evidence:
    """The evidence in *run_dir* for a review of *paper*."""
    from berb.pipeline.experiment_repair import _load_experiment_code
    from berb.pipeline.stage_impls._paper_writing import _reported_version

    summary: dict[str, Any] = {}
    for name in ("experiment_summary_best.json", "experiment_summary.json"):
        loaded = _safe_json_loads(_read_prior_artifact(run_dir, name) or "", {})
        if isinstance(loaded, dict) and loaded.get("condition_summaries"):
            summary = loaded
            break
    conditions = summary.get("condition_summaries") or {}
    values = {
        str(name): _numbers(entry.get("metrics"))
        for name, entry in conditions.items()
        if isinstance(entry, dict)
    }
    version, _ = _reported_version(run_dir)
    program = (read_sources(version) if version else {}) or _load_experiment_code(run_dir)
    plan = _read_prior_artifact(run_dir, "exp_plan.yaml") or ""
    sources: dict[str, str] = {}
    for line in (_read_prior_artifact(run_dir, "candidates.jsonl") or "").splitlines():
        row = _safe_json_loads(line, {})
        if isinstance(row, dict) and row.get("cite_key") and row.get("abstract"):
            sources[str(row["cite_key"])] = f"Title: {row.get('title')}\n\n{row['abstract']}"
    return Evidence(
        paper=paper,
        results=(
            "## Measured values (condition: quantity: value)\n"
            + json.dumps(values, ensure_ascii=False, indent=0)
            + statements_block(summary)
            + f"\n\n## The plan of the experiment\n{plan}"
        ),
        values=values,
        program=program,
        sources=sources,
    )


@dataclass
class ReplyLog:
    """Replies that were paid for, by question, so that a stage that starts again asks once."""

    path: Path
    replies: dict[str, Reply] = field(default_factory=dict)

    @classmethod
    def open(cls, path: Path) -> ReplyLog:
        log = cls(path)
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        for line in text.splitlines():
            row = _safe_json_loads(line, {})
            if isinstance(row, dict) and {"key", "text", "model"} <= row.keys():
                log.replies[row["key"]] = Reply(row["text"], row["model"])
        return log

    @staticmethod
    def key(task: str, prompt: str) -> str:
        return hashlib.sha256(f"{task}\n{prompt}".encode()).hexdigest()

    def add(self, key: str, task: str, reply: Reply) -> None:
        self.replies[key] = reply
        row = {"key": key, "task": task, "model": reply.model, "text": reply.text}
        with self.path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(row, ensure_ascii=False) + "\n")


@dataclass
class Asker:
    """Model calls by registry task, which never touch the money kept for later stages."""

    llm: LLMClient
    config: RCConfig
    keep_usd: float
    refused: int = 0
    stop_at_usd: float = math.inf
    """Total cost of the run that these calls must not exceed."""

    log: ReplyLog | None = None

    def ask(self, task: str, max_tokens: int, *, whole: bool = False, as_json: bool = True) -> Ask:
        """A caller for *task*. With *whole*, a reply cut at the limit counts as none."""

        def call(prompt: str) -> Reply:
            key = ReplyLog.key(task, prompt)
            if self.log is not None and key in self.log.replies:
                return self.log.replies[key]
            tracker = get_cost_tracker()
            longest = max_tokens + _REASONING_HEADROOM[TASK_PROFILES[task].effort]
            most = tracker.most_usd(resolve(task, self.config), len(prompt), longest)
            within = tracker.total_usd() + most <= self.stop_at_usd
            if not within or not tracker.can_afford(most, self.keep_usd):
                self.refused += 1
                raise RuntimeError(f"No money for a call of up to ${most:.2f} to {task}")
            response = _chat_with_prompt(
                self.llm, "", prompt, json_mode=as_json, max_tokens=max_tokens, task=task
            )
            if whole and getattr(response, "truncated", False):
                raise RuntimeError(f"The reply of {task} was cut at the limit")
            reply = Reply(response.content, response.model)
            if self.log is not None and reply.text.strip():
                self.log.add(key, task, reply)
            return reply

        return call


def checkers(objection: Objection, answered: Mapping[str, str], config: RCConfig) -> list[str]:
    """The tasks that may decide *objection*, best first: no vendor that raised it, if possible.

    Nor does the vendor of the program's writer judge the program.
    """

    def vendor(task: str) -> str:
        return provider_family(answered.get(task) or resolve(task, config))

    tasks = list(SEATS)
    if objection.kind is EvidenceKind.PROGRAM:
        tasks = ["code_review", *(t for t in SEATS if vendor(t) != vendor("code"))]
    elif objection.kind is EvidenceKind.SOURCE:
        tasks = [_CITATIONS, *SEATS]
    raisers = {vendor(task) for task in objection.raised_by}
    return [t for t in tasks if vendor(t) not in raisers] or tasks


_CHEAP_TO_DECIDE = (EvidenceKind.NUMBER, EvidenceKind.SOURCE)


def in_order_of_checking(objections: Sequence[Objection]) -> list[Objection]:
    """What a limited budget should decide first.

    Cheap questions come first, and a second comment on a passage waits until each has had one.
    """
    seen: dict[str, int] = {}
    keyed: list[tuple[int, int, Objection]] = []
    for o in objections:
        cheap = o.kind in _CHEAP_TO_DECIDE
        keyed.append((0 if cheap else 1, seen.get(o.passage, 0), o))
        if o.severity is ObjectionSeverity.SERIOUS:
            seen[o.passage] = seen.get(o.passage, 0) + 1
    return [o for *_, o in sorted(keyed, key=lambda k: k[:2])]


@dataclass(frozen=True)
class ReviewReport:
    panel: PanelResult
    objections: tuple[Objection, ...]
    answers: Mapping[str, Sequence[Answer]] = field(default_factory=dict)
    refused_calls: int = 0

    def to_dict(self, paper: str) -> dict[str, Any]:
        return {
            "paper_sha256": hashlib.sha256(paper.encode()).hexdigest(),
            "answered": self.panel.answered,
            "vendors": sorted(self.panel.vendors),
            "dropped": self.panel.dropped,
            "calls_without_money": self.refused_calls,
            "objections": [
                dataclasses.asdict(o)
                | {"answers": [dataclasses.asdict(a) for a in self.answers.get(o.id, ())]}
                for o in self.objections
            ],
        }


def review(
    evidence: Evidence, config: RCConfig, llm: LLMClient, *, keep_usd: float
) -> ReviewReport:
    """Comments of every critic and of the citation check, each serious one decided if possible."""
    asker = Asker(llm, config, keep_usd)
    panel, raised = read_paper(evidence, asker)
    settled, answers = decide_serious(raised, evidence, asker, panel.answered)
    return ReviewReport(panel, settled, answers, asker.refused)


def read_paper(
    evidence: Evidence, asker: Asker, settled: Sequence[Objection] = ()
) -> tuple[PanelResult, list[Objection]]:
    """What the critics answered, and every comment of theirs and of the citation check."""
    seats = [Seat(task, asker.ask(task, _CRITIC_TOKENS)) for task in CRITICS]
    panel = convene(evidence.paper, evidence.for_critics(), seats, settled)
    on_sources = check_citations(
        evidence.paper,
        evidence.sources,
        asker.ask(_CITATIONS, _CHECK_TOKENS),
        raised_by=_CITATIONS,
    )
    return panel, merged([*panel.objections, *on_sources])


def decide_serious(
    raised: Sequence[Objection],
    evidence: Evidence,
    asker: Asker,
    answered: Mapping[str, str],
) -> tuple[tuple[Objection, ...], dict[str, list[Answer]]]:
    """Every comment, the serious ones decided if possible, and the answers that decided them."""

    def check_by(task: str) -> Check:
        ask = asker.ask(task, _CHECK_TOKENS)
        return lambda o: ask_blind(o, evidence.deciding(o), ask, by=task)

    settled: list[Objection] = []
    answers: dict[str, list[Answer]] = {}
    for objection in in_order_of_checking(raised):
        if objection.severity is ObjectionSeverity.SERIOUS:
            checks: list[Check] = []
            if evidence.deciding(objection):
                checks = [check_by(t) for t in checkers(objection, answered, asker.config)[:2]]
            if objection.kind is EvidenceKind.NUMBER:
                checks = [lambda o: check_number(o, evidence.values), *checks[:1]]
            if checks:
                objection, answers[objection.id] = decide(objection, checks)
            else:
                objection = objection.moved_to(Status.UNDECIDED)
        settled.append(objection)
    return tuple(settled), answers


_HEADINGS = {
    Status.CONFIRMED: "Confirmed",
    Status.UNDECIDED: "Undecided, for you to judge",
    Status.RAISED: "Minor, not checked",
    Status.REJECTED: "Rejected by the evidence",
}


def to_markdown(report: ReviewReport) -> str:
    """The report for a person: what was confirmed first, with the evidence."""
    models = ", ".join(report.panel.answered.values()) or "none"
    lines = ["# Review by several models", "", f"Critics that answered: {models}."]
    if len(report.panel.vendors) < 2:
        lines.append("Fewer than two vendors answered, so this is one opinion at most.")
    if report.refused_calls:
        lines.append(f"{report.refused_calls} call(s) were not made, to stay within the budget.")
    for status, heading in _HEADINGS.items():
        group = [o for o in report.objections if o.status is status]
        if not group:
            continue
        lines += ["", f"## {heading} ({len(group)})"]
        for o in group:
            lines += [
                "",
                f"### {o.claim}",
                "",
                f"> {' '.join(o.passage.split())}",
                "",
                f"Raised by: {', '.join(o.raised_by)}. Decided by: {o.kind.value}.",
            ]
            lines += [
                f"- {a.by}: {a.side.value}"
                + ("" if a.verified else " (the quote is not in the evidence)")
                + (f", \u201c{' '.join(a.quote.split())}\u201d" if a.quote else "")
                for a in report.answers.get(o.id, ())
            ]
    return "\n".join(lines) + "\n"


def write_report(out: Path, report: ReviewReport, paper: str) -> tuple[str, ...]:
    (out / "objections.json").write_text(
        json.dumps(report.to_dict(paper), indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (out / "objections.md").write_text(to_markdown(report), encoding="utf-8")
    return ("objections.json", "objections.md")


def report(
    stage_dir: Path, run_dir: Path, paper: str, config: RCConfig, llm: LLMClient | None
) -> tuple[str, ...]:
    """Run the review if it is switched on. Returns the files written; fails open."""
    if llm is None or config.writing.refinement.strategy != "objections":
        return ()
    if not routes_by_stage(config):
        logger.warning("Stage 18: a review by several models needs models.by_stage on OpenRouter")
        return ()
    try:
        found = review(
            collect_evidence(run_dir, paper), config, llm, keep_usd=KEEP_FOR_LATER_STAGES_USD
        )
        return write_report(stage_dir, found, paper)
    except SpendingLimitReachedError:
        raise
    except Exception:  # noqa: BLE001 - the usual review still runs
        logger.warning("Stage 18: the review by several models failed", exc_info=True)
        return ()
