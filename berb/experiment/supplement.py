"""One small extra run that answers a comment on a finished paper.

The order makes it safe: the question, the rule and the time limit are on disk before the program is
written; another model reviews the program; it must reproduce its known result; and code, not a
model, compares what it printed with the rule. The first failure ends it. The verdicts of the main
experiment are never touched. Calls to models and the sandbox are passed in.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from berb.config import ExperimentConfig
from berb.experiment import julia_review
from berb.experiment.checks import (
    Check,
    CheckStatus,
    Purpose,
    evaluate,
    planned_checks,
    read_check,
    read_values,
)
from berb.experiment.sandbox import SandboxResult, extract_statements
from berb.utils.model_json import ask_json, read_entries
from berb.utils.sanitize import wrap_untrusted

logger = logging.getLogger(__name__)

RULE_FILE = "rule.json"
RESULT_FILE = "result.json"
SUPPLEMENTS = "supplement_results.json"
"""In the folder of stage 19: the results of all its extra runs, a list."""

LABEL = "added after the main results"
"""What a paper must say about such a run."""

_MAX_RULES = 3

_DESIGN = """A referee's comment on a paper about a numerical experiment was found to be right, and only a number
that was not measured can answer it. Plan one small extra run for it.

{comment}

{evidence}

The run changes the program above as little as possible and takes at most {seconds} seconds on one
computer. Fix now, before any result exists, one to {most} quantities and the limit each must keep for
the paper's passage to stand. Take a limit from theory, from the paper's own rules or from the spread
of the measured values, and say so. Do not choose one that the values above already decide.

Reply with JSON only:
{{"question": "what the run must answer",
  "method": "what changes in the program: conditions, sizes, seeds, quantities",
  "checks": [{{"name": "lower_case_name", "quantity": "what is measured and how",
    "comparator": "lt, lte, gt or gte", "limit": number,
    "meaning": "what is true if the limit is not kept"}}]}}
If no run of this size can answer it, reply {{"checks": []}}."""

_WRITE = """Change this Julia project so that it does only the small extra run below.

{plan}

PROJECT:
{project}

- Keep the equations, the integrator and `main.jl validate` as they are, unless the run needs another.
- Leave out the conditions of the main experiment that the run does not need.
- The whole run has {seconds} seconds, Julia's compilation included. Stop cleanly at 80% of that.
- For each of the `checks` print println("check: $name = $value") with its name.

Return every file of the new project in full, each in a ```filename:xxx.jl block.
"""


@dataclass(frozen=True)
class Supplement:
    """What is fixed before the program exists."""

    comment_id: str
    question: str
    method: str
    checks: tuple[Check, ...]
    """Each holds if the passage of the paper stands."""

    timeout_sec: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "comment_id": self.comment_id,
            "question": self.question,
            "method": self.method,
            "checks": [check.to_dict() for check in self.checks],
            "timeout_sec": self.timeout_sec,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Supplement:
        return cls(
            comment_id=raw["comment_id"],
            question=raw["question"],
            method=raw["method"],
            checks=planned_checks(raw),
            timeout_sec=raw["timeout_sec"],
        )


@dataclass(frozen=True)
class Outcome:
    """What came out. Without ``failure`` every check was measured."""

    failure: str = ""
    result: Mapping[str, Any] | None = None
    """In the form of ``experiment_summary.json``, so the same code reads its numbers."""


def folder_of(stage_dir: Path, comment_id: str) -> Path:
    """Where the extra run for a comment keeps its files; the program is in ``experiment``."""
    return stage_dir / f"extra_run_{comment_id}"


def programs_of(run_dir: Path) -> list[Path]:
    """The programs behind the extra runs that the paper may report, in their order."""
    found: list[Path] = []
    for path in sorted(run_dir.glob(f"stage-19*/{SUPPLEMENTS}")):
        for result in json.loads(path.read_text(encoding="utf-8")):
            found.append(folder_of(path.parent, result["comment_id"]) / "experiment")
    return [project for project in found if project.is_dir()]


def design(
    comment_id: str, comment: str, evidence: str, ask: Callable[[str], str], timeout_sec: int
) -> Supplement | None:
    """Question, method and rule of a run, or None if the model sees no run that could answer."""
    reply = ask_json(
        ask,
        _DESIGN.format(
            comment=wrap_untrusted(comment, "comment"),
            evidence=wrap_untrusted(evidence, "evidence"),
            seconds=timeout_sec,
            most=_MAX_RULES,
        ),
    )
    found = [read_check(entry, Purpose.FAILURE) for entry in read_entries(reply, "checks")]
    checks = tuple(check for check in found if check is not None)[:_MAX_RULES]
    question, method = (str((reply or {}).get(key) or "").strip() for key in ("question", "method"))
    if not checks or not question or not method:
        return None
    return Supplement(comment_id, question, method, checks, timeout_sec)


def fix_rule(folder: Path, supplement: Supplement) -> Supplement:
    """Save the rule. One that is already there wins: it was fixed first."""
    path = folder / RULE_FILE
    if path.is_file():
        return Supplement.from_dict(json.loads(path.read_text(encoding="utf-8")))
    folder.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(supplement.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return supplement


def carry_out(
    folder: Path,
    supplement: Supplement,
    program: Mapping[str, str],
    experiment: ExperimentConfig,
    *,
    topic: str,
    rewrite: julia_review.Rewrite,
    ask_reviewer: julia_review.AskReviewer,
    run: Callable[[Path, int], SandboxResult],
) -> Outcome:
    """Fix the rule, then write, check, review and run the program, and compare with the rule.

    *folder* keeps everything. A run that finished there is read, not repeated.
    """
    saved = folder / RESULT_FILE
    if saved.is_file():
        return Outcome(result=json.loads(saved.read_text(encoding="utf-8")))
    supplement = fix_rule(folder, supplement)
    experiment = dataclasses.replace(experiment, time_budget_sec=supplement.timeout_sec)
    plan = json.dumps(supplement.to_dict(), indent=1, ensure_ascii=False)

    written = rewrite(
        _WRITE.format(
            plan=plan, project=julia_review.project_text(program), seconds=supplement.timeout_sec
        )
    )
    files, problems = julia_review.repair_project(
        julia_review.only_julia(written), experiment, rewrite
    )
    if problems:
        return Outcome(f"its program did not pass the checks: {problems[:500]}")
    files, review = julia_review.review_project(
        files, experiment, topic=topic, plan=plan, rewrite=rewrite, ask_reviewer=ask_reviewer
    )
    (folder / "julia_review.json").write_text(json.dumps(review, indent=2), encoding="utf-8")
    if "problems" not in review:
        return Outcome("no second model reviewed its program")
    if fault := julia_review.rejection(review):
        return Outcome(f"its program was refused: {fault[:500]}")

    project = folder / "experiment"
    project.mkdir(exist_ok=True)
    for old in project.glob("*.jl"):
        old.unlink()
    for name, code in files.items():
        (project / name).write_text(code, encoding="utf-8")
    done = run(project, supplement.timeout_sec)
    (folder / "output.txt").write_text(done.stdout, encoding="utf-8")
    if done.timed_out:
        return Outcome(f"it did not finish within {supplement.timeout_sec} seconds")
    if done.returncode != 0:
        return Outcome(f"it stopped with an error: {done.stderr[:500]}")

    checks = evaluate(supplement.checks, read_values(done.stdout))
    missing = [c.check.name for c in checks if c.status is CheckStatus.NOT_MEASURED]
    if missing:
        return Outcome(f"it did not measure {', '.join(missing)}")
    result = {
        **supplement.to_dict(),
        "checks": [check.to_dict() for check in checks],
        "metric_key": experiment.metric_key,
        "best_run": {"metrics": done.metrics, "elapsed_sec": done.elapsed_sec},
        # Its own "verdict:" lines are left out: the rule decides, and only about this question.
        "statements": [s for s in extract_statements(done.stdout) if s.startswith("note:")],
    }
    saved.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    return Outcome(result=result)


def describe(result: Mapping[str, Any]) -> str:
    """The run and its outcome in words, for the author and the critics."""
    lines = [
        f"Small extra run, {LABEL}. It decides no hypothesis of the paper.",
        f"Question: {result['question']}",
        f"Method: {result['method']}",
    ]
    for check in evaluate(
        planned_checks(result), {c["name"]: [c["value"]] for c in result["checks"]}
    ):
        kept = "kept" if check.status is CheckStatus.PASSED else "NOT kept"
        lines.append(
            f"{check.check.limit.metric_key}: {check.value:g}. Limit fixed before the run: "
            f"{check.check.limit}, {kept}. If not kept: {check.check.meaning}"
        )
    metrics = {k: v for k, v in result["best_run"]["metrics"].items() if "/" in k}
    lines += [f"Measured: {json.dumps(metrics)}", *result["statements"]]
    return "\n".join(lines)
