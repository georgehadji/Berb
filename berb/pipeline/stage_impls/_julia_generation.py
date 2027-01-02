"""Stage 10 for domains whose numerical experiments are written in Julia."""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path

from berb.config import RCConfig
from berb.domains.detector import DomainProfile
from berb.experiment import julia
from berb.experiment.validator import format_issues_for_llm
from berb.llm.client import LLMClient
from berb.pipeline._helpers import (
    StageResult,
    _chat_with_prompt,
    _extract_multi_file_blocks,
    _read_prior_artifact,
    _safe_json_loads,
    _utcnow_iso,
)
from berb.pipeline._io_helpers import _extract_rewrite
from berb.pipeline.orchestrator_bridge import write_files
from berb.pipeline.stages import Stage, StageStatus

logger = logging.getLogger(__name__)

_MAX_REPAIRS = 4
_MAX_REVIEWS = 2
_MAX_TOKENS = 16384

_SYSTEM = (
    "You are a computational scientist who writes correct, fast Julia for numerical experiments "
    "in {field}. You implement the real equations and methods, and never invent results."
)

_GENERATE = """Write the Julia project that carries out this experiment plan.

TOPIC: {topic}

HYPOTHESES:
{hypotheses}

EXPERIMENT PLAN:
{plan}

SUGGESTED FILES:
{structure}

{guidance}

REQUIREMENTS:
- Implement every condition of the plan, under the plan's names, and give each one the same initial
  conditions. Conditions must really differ in method or parameters.
- Choose the known result for `main.jl validate` so that it tests the equations and the method the
  experiment depends on.
- A condition that covers a range of a parameter prints one result for each value, as
  condition=<name>_<value>. Results derived from others, such as the ratio of a predicted to a
  measured value, go on lines of the same form with their own metric name.
- Use at least 3 seeds (or 3 independent samples of initial conditions) per condition.
- The whole run has {budget} seconds on one computer, Julia's compilation included. Time a small case
  first, choose sizes from that, and stop cleanly at 80% of the time with what is done.
  Forecast the time from what runs are expected to take, not from every one reaching its cap. If the
  forecast is too long, print it and make the sizes smaller; never end without results for that.
- `{metric}` is the primary metric: define it in a comment in main.jl. It describes the system, so
  never tune anything to make it smaller or larger.
"""

_ONE_FILE = """
THIS TASK: write only `{name}`. Its part: {role}
The project has exactly these files, written in this order: {names}. You see those already written;
use their names and signatures as they are. Only main.jl includes the others, in this order, and
handles `validate`. Reply with the code of `{name}` alone, without a filename block.
"""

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


def _project_text(files: dict[str, str]) -> str:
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


def _problems(files: dict[str, str], config: RCConfig) -> str:
    """What the checks find wrong, as text for the model; empty if nothing."""
    if julia.JULIA_MAIN not in files:
        return "main.jl is missing."
    found = [
        f"### {name}\n{format_issues_for_llm(validation)}"
        for name, validation in julia.check_files(files, config.experiment).items()
        if not validation.ok
    ]
    metric = config.experiment.metric_key
    if not any("condition=" in code and f"{metric}:" in code for code in files.values()):
        found.append(f"No file prints result lines of the form `condition=... {metric}: <number>`.")
    if not found:
        wrong = julia.known_result_problem_in(files, config.experiment.sandbox)
        found = [wrong] if wrong else []
    return "\n\n".join(found)


def generate_julia_project(
    stage_dir: Path,
    run_dir: Path,
    config: RCConfig,
    profile: DomainProfile,
    exp_plan: str,
    llm: LLMClient,
) -> StageResult:
    """Write, check, repair and review the Julia project of stage 10."""
    experiment = config.experiment
    topic = config.research.topic

    def failed(error: str) -> StageResult:
        logger.error("Stage 10: %s", error)
        return StageResult(
            stage=Stage.CODE_GENERATION, status=StageStatus.FAILED, artifacts=(), error=error
        )

    missing = julia.unavailable(experiment)
    if missing:
        return failed(missing)
    advice = julia.gpu_advice()
    if advice:
        logger.warning("Stage 10: %s", advice)

    system = _SYSTEM.replace("{field}", profile.display_name)
    rules = julia.rules(experiment)

    def ask(prompt: str) -> str:
        return _chat_with_prompt(llm, system, prompt + rules, max_tokens=_MAX_TOKENS).content

    def repaired(files: dict[str, str]) -> tuple[dict[str, str], str]:
        problems = _problems(files, config)
        for attempt in range(1, _MAX_REPAIRS + 1):
            if not problems:
                break
            logger.info("Stage 10: Julia repair %d/%d: %s", attempt, _MAX_REPAIRS, problems[:300])
            reply = ask(_REPAIR.format(problems=problems, project=_project_text(files)))
            files = _julia_only({**files, **_extract_rewrite(reply)})
            problems = _problems(files, config)
        return files, problems

    task = _GENERATE.format(
        topic=topic,
        hypotheses=_read_prior_artifact(run_dir, "hypotheses.md") or "(in the plan)",
        plan=exp_plan,
        structure="\n".join(f"- {f}: {d}" for f, d in profile.typical_file_structure.items()),
        guidance="\n".join(
            (
                profile.code_generation_hints,
                profile.compute_budget_guidance,
                profile.dataset_guidance,
            )
        ),
        budget=experiment.time_budget_sec,
        metric=experiment.metric_key,
    )
    files: dict[str, str] = {}
    problems = ""
    writer = "berb"
    if experiment.orchestrator.enabled:
        roles = _julia_only(profile.typical_file_structure)
        roles[julia.JULIA_MAIN] = roles.pop(julia.JULIA_MAIN, "Entry point")  # last
        files = write_files(
            experiment.orchestrator,
            stage_dir / "orchestrator",
            description=f"A Julia program for a numerical experiment. Topic: {topic}",
            success_criteria="The program runs, reproduces a known result and tests the plan.",
            prompts={
                name: task
                + rules
                + _ONE_FILE.format(name=name, role=role, names=", ".join(f"`{n}`" for n in roles))
                for name, role in roles.items()
            },
        )
        if files:
            files, problems = repaired(_julia_only(files))
        if files and not problems:
            writer = "AI Orchestrator"
        else:
            logger.warning("Stage 10: AI Orchestrator gave no usable project; Berb writes it")
    if writer == "berb":
        files, problems = repaired(_julia_only(_extract_multi_file_blocks(ask(task))))
    if problems:
        return failed(
            f"The Julia project still has problems after {_MAX_REPAIRS} repairs: {problems}"
        )

    review: dict[str, object] = {}
    for _ in range(_MAX_REVIEWS):
        answer = _chat_with_prompt(
            llm,
            system,
            _REVIEW.format(
                topic=topic,
                plan=exp_plan,
                project=_project_text(files),
                tolerance=experiment.sandbox.julia_validation_tolerance,
                device_file=julia.DEVICE_FILE,
            ),
            max_tokens=_MAX_TOKENS,
            json_mode=True,
            task="code_review",
        )
        parsed = _safe_json_loads(answer.content, {})
        review = parsed if isinstance(parsed, dict) else {}
        review["reviewed_by"] = answer.model
        faults = _faults(review)
        if faults is None:
            logger.warning("Stage 10: %s gave no verdict on the project", answer.model)
            continue
        if not faults:
            break
        reply = ask(
            _REPAIR.format(
                problems="\n".join(f"- {fault}" for fault in faults), project=_project_text(files)
            )
        )
        candidate, problems = repaired(_julia_only({**files, **_extract_rewrite(reply)}))
        if problems:
            logger.warning("Stage 10: review fix rejected, it broke the checks")
            break
        if all(code.strip() == files.get(name, "").strip() for name, code in candidate.items()):
            logger.warning("Stage 10: the reply to the review changed nothing")
            break
        files = candidate
        review["fixed"] = True

    project = stage_dir / "experiment"
    if project.exists():
        shutil.rmtree(project)
    project.mkdir(parents=True)
    for name, code in files.items():
        (project / name).write_text(code, encoding="utf-8")
    (stage_dir / "julia_review.json").write_text(json.dumps(review, indent=2), encoding="utf-8")
    (stage_dir / "experiment_spec.md").write_text(
        f"""# Experiment Specification

## Topic
{topic}

## Project
Julia, {len(files)} file(s), first version by {writer}: {", ".join(f"`{f}`" for f in sorted(files))}. Entry point: `main.jl`

## Outputs
Lines `condition=<name> seed=<seed> {experiment.metric_key}: <value>` on standard output

## Constraints
- Time budget per run: {experiment.time_budget_sec}s
- Max iterations: {experiment.max_iterations}
- No external data, no network

## Generated
{_utcnow_iso()}
""",
        encoding="utf-8",
    )
    if review.get("tests_the_plan") is False and not review.get("fixed"):
        return failed(f"The experiment does not test the plan: {review.get('problems')}")
    if _known_result_is_bad(review) and not review.get("fixed"):
        return failed(f"The known result does not check the program: {review['known_result']}")
    artifacts = ("experiment/", "experiment_spec.md", "julia_review.json")
    return StageResult(
        stage=Stage.CODE_GENERATION,
        status=StageStatus.DONE,
        artifacts=artifacts,
        evidence_refs=tuple(f"stage-10/{a}" for a in artifacts),
    )


def _julia_only(files: dict[str, str]) -> dict[str, str]:
    return julia.with_device({n: code for n, code in files.items() if n.endswith(".jl")})
