"""Check, repair and review a Julia project before it runs.

One model writes the program and another reviews it. The same rules hold for a new project
(stage 10) and for one that was changed later (stage 13). The calls to the models are passed in.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

from berb.config import ExperimentConfig
from berb.experiment import julia
from berb.experiment.validator import format_issues_for_llm

logger = logging.getLogger(__name__)

MAX_REPAIRS = 4
_MAX_REVIEWS = 2

Files = dict[str, str]
Rewrite = Callable[[str], Files]
"""Sends a prompt to the writer of the program; returns the files of the reply."""
AskReviewer = Callable[[str], dict[str, Any]]
"""Sends a prompt to the reviewer; returns its JSON reply, empty if there was none."""

_REPAIR = """Fix these problems in the Julia project:

{problems}

PROJECT:
{project}

Return every file you change in full, each in a ```filename:xxx.jl block. Change nothing else.
"""

_REVIEW = """Review this Julia project before it runs. Another model wrote it.

TOPIC: {topic}

EXPERIMENT PLAN:
{plan}

PROJECT:
{project}

Look only for faults that would make the results wrong or beside the point: wrong equations of motion,
maps or derivatives; a deviation vector or tangent map that does not match the map or flow; an
integrator that is not what its name says; conditions that are identical; made-up results; data
races between threads; an experiment that does not test the plan; methods it will not run because of an undefined name or a wrong argument type. Ignore style.
Name two more kinds of fault: many independent items computed outside `{device_file}` with no comment
that says why, and whole trajectories stored that nothing uses. `{device_file}` is supplied and
tested: judge how it is used, and ask for no change in it.

Judge the known result of `main.jl validate` separately, because the writer chose it. The command has
run and came within a relative error of {tolerance} of the value in the code, which does not show that
the value is right. Derive or recall the value yourself before you trust the comment that names its
source. Then decide:
- right: the known value is correct for exactly these parameters, units and definitions.
- tests_the_method: it calls the experiment's own functions, does not copy its answer, and would miss
  the tolerance if the equations, the integrator or the indicator the experiment depends on were wrong.

Reply with JSON only:
{{"tests_the_plan": true or false,
"known_result": {{"right": true or false, "tests_the_method": true or false,
"why": "your own value and how you got it; if either is false, the known result to use instead"}},
"problems": ["file: what is wrong and the fix"]}}
"""


def project_text(files: Mapping[str, str]) -> str:
    """The files as named code blocks, the form in which a model returns them."""
    return "\n\n".join(f"```filename:{name}\n{code}\n```" for name, code in sorted(files.items()))


def _faults(review: dict[str, object]) -> list[str] | None:
    """What the reviewer wants fixed, or None if the reply holds no verdict."""
    problems = review.get("problems")
    if not isinstance(problems, list):
        return None
    faults = [str(problem) for problem in problems]
    if _known_result_is_bad(review):
        faults.append(f"main.jl: the known result of `validate`: {review['known_result']}")
    return faults


def _known_result_is_bad(review: dict[str, object]) -> bool:
    known = review.get("known_result")
    return isinstance(known, dict) and (
        known.get("right") is False or known.get("tests_the_method") is False
    )


def _problems(files: dict[str, str], experiment: ExperimentConfig) -> str:
    """What the checks find wrong, as text for the model; empty if nothing."""
    if julia.JULIA_MAIN not in files:
        return "main.jl is missing."
    found = [
        f"### {name}\n{format_issues_for_llm(validation)}"
        for name, validation in julia.check_files(files, experiment).items()
        if not validation.ok
    ]
    metric = experiment.metric_key
    if not any("condition=" in code and f"{metric}:" in code for code in files.values()):
        found.append(f"No file prints result lines of the form `condition=... {metric}: <number>`.")
    if not found:
        wrong = julia.known_result_problem_in(files, experiment.sandbox)
        found = [wrong] if wrong else []
    return "\n\n".join(found)


def only_julia(files: Files) -> Files:
    """The Julia files, with Berb's own device file."""
    return julia.with_device({n: code for n, code in files.items() if n.endswith(".jl")})


def repair_project(
    files: Files, experiment: ExperimentConfig, rewrite: Rewrite
) -> tuple[Files, str]:
    """Have the writer fix what the checks find. Returns the files and what is still wrong."""
    problems = _problems(files, experiment)
    for attempt in range(1, MAX_REPAIRS + 1):
        if not problems:
            break
        logger.info("Julia repair %d/%d: %s", attempt, MAX_REPAIRS, problems[:300])
        reply = rewrite(_REPAIR.format(problems=problems, project=project_text(files)))
        files = only_julia({**files, **reply})
        problems = _problems(files, experiment)
    return files, problems


def review_project(
    files: Files,
    experiment: ExperimentConfig,
    *,
    topic: str,
    plan: str,
    rewrite: Rewrite,
    ask_reviewer: AskReviewer,
) -> tuple[Files, dict[str, Any]]:
    """Have another model review the project and the writer fix what it finds.

    Returns the files and the last review, with ``fixed`` if a fix was accepted after it. See
    :func:`rejection` for what to do with a project whose faults stayed.
    """
    review: dict[str, Any] = {}
    for _ in range(_MAX_REVIEWS):
        review = ask_reviewer(
            _REVIEW.format(
                topic=topic,
                plan=plan,
                project=project_text(files),
                tolerance=experiment.sandbox.julia_validation_tolerance,
                device_file=julia.DEVICE_FILE,
            )
        )
        faults = _faults(review)
        if faults is None:
            logger.warning("%s gave no verdict on the Julia project", review.get("reviewed_by"))
            continue
        if not faults:
            break
        reply = rewrite(
            _REPAIR.format(
                problems="\n".join(f"- {fault}" for fault in faults), project=project_text(files)
            )
        )
        candidate, problems = repair_project(only_julia({**files, **reply}), experiment, rewrite)
        if problems:
            logger.warning("Julia review: fix rejected, it broke the checks")
            break
        if same_code(candidate, files):
            logger.warning("Julia review: the reply changed nothing")
            break
        files = candidate
        review["fixed"] = True
    return files, review


def same_code(new: Files, old: Files) -> bool:
    """True if no file of *new* differs from *old*."""
    return all(code.strip() == old.get(name, "").strip() for name, code in new.items())


def rejection(review: dict[str, Any]) -> str:
    """Why the project must not run, or "". Only faults that no fix answered count."""
    if review.get("fixed"):
        return ""
    if review.get("tests_the_plan") is False:
        return f"The experiment does not test the plan: {review.get('problems')}"
    if _known_result_is_bad(review):
        return f"The known result does not check the program: {review['known_result']}"
    return ""
