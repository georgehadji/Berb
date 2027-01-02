"""Stage 10 for domains whose numerical experiments are written in Julia."""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path
from typing import Any

from berb.config import ExperimentConfig, RCConfig
from berb.domains.detector import DomainProfile
from berb.experiment import julia, julia_review
from berb.experiment.julia_review import only_julia, rejection, repair_project, review_project
from berb.llm.client import LLMClient
from berb.llm.cost_tracker import SpendingLimitReachedError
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


def _writer(llm: LLMClient, system: str, experiment: ExperimentConfig) -> julia_review.Rewrite:
    def rewrite(prompt: str) -> dict[str, str]:
        reply = _chat_with_prompt(
            llm, system, prompt + julia.rules(experiment), max_tokens=_MAX_TOKENS
        )
        return _extract_rewrite(reply.content)

    return rewrite


def _reviewer(llm: LLMClient, system: str) -> julia_review.AskReviewer:
    def ask(prompt: str) -> dict[str, Any]:
        answer = _chat_with_prompt(
            llm, system, prompt, max_tokens=_MAX_TOKENS, json_mode=True, task="code_review"
        )
        parsed = _safe_json_loads(answer.content, {})
        return {**(parsed if isinstance(parsed, dict) else {}), "reviewed_by": answer.model}

    return ask


def review_changed_project(
    files: dict[str, str], config: RCConfig, plan: str, llm: LLMClient
) -> tuple[dict[str, str], dict[str, Any]]:
    """Review a project that was changed after stage 10, by the same rules.

    A review that fails is recorded and does not stop the run; the spending limit does.
    """
    system = _SYSTEM.replace("{field}", ", ".join(config.research.domains) or "physics")
    try:
        return review_project(
            files,
            config.experiment,
            topic=config.research.topic,
            plan=plan,
            rewrite=_writer(llm, system, config.experiment),
            ask_reviewer=_reviewer(llm, system),
        )
    except SpendingLimitReachedError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("The changed Julia project was not reviewed: %s", exc)
        return files, {"not_reviewed": str(exc)}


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

    rewrite = _writer(llm, system, experiment)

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
        roles = only_julia(profile.typical_file_structure)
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
            files, problems = repair_project(only_julia(files), experiment, rewrite)
        if files and not problems:
            writer = "AI Orchestrator"
        else:
            logger.warning("Stage 10: AI Orchestrator gave no usable project; Berb writes it")
    if writer == "berb":
        files, problems = repair_project(
            only_julia(
                _extract_multi_file_blocks(
                    _chat_with_prompt(llm, system, task + rules, max_tokens=_MAX_TOKENS).content
                )
            ),
            experiment,
            rewrite,
        )
    if problems:
        return failed(
            f"The Julia project still has problems after {julia_review.MAX_REPAIRS} repairs: {problems}"
        )

    files, review = review_project(
        files,
        experiment,
        topic=topic,
        plan=exp_plan,
        rewrite=rewrite,
        ask_reviewer=_reviewer(llm, system),
    )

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
    if error := rejection(review):
        return failed(error)
    artifacts = ("experiment/", "experiment_spec.md", "julia_review.json")
    return StageResult(
        stage=Stage.CODE_GENERATION,
        status=StageStatus.DONE,
        artifacts=artifacts,
        evidence_refs=tuple(f"stage-10/{a}" for a in artifacts),
    )
