"""Lets AI Orchestrator (a separate program) write the files of a Julia project.

Off by default: `experiment.orchestrator.enabled`. It runs `write-files` in the
Orchestrator's own folder and Python environment. What it writes is a draft: stage 10
checks, repairs and reviews it like its own, and never relies on the Orchestrator's status.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from berb.config import OrchestratorConfig
from berb.experiment.sandbox import _run_with_timeout, safe_subprocess_env
from berb.llm.cost_tracker import CostEvent, current_attribution, get_cost_tracker

logger = logging.getLogger(__name__)

_REPORT = "write-files-report.json"
_PYTHONS = (
    ".venv/Scripts/python.exe",
    ".venv/bin/python",
    "venv/Scripts/python.exe",
    "venv/bin/python",
)


def orchestrator_python(folder: Path) -> str:
    """The Python of the Orchestrator's virtual environment, else the one running Berb."""
    found = (folder / name for name in _PYTHONS)
    return next((str(path) for path in found if path.is_file()), sys.executable)


def orchestrator_env(api_key_env: str) -> dict[str, str]:
    """Berb's environment without its secrets, except the one key that pays for the models."""
    env = safe_subprocess_env()
    if os.environ.get(api_key_env):
        env[api_key_env] = os.environ[api_key_env]
    return env


def write_files(
    config: OrchestratorConfig,
    workspace: Path,
    *,
    description: str,
    success_criteria: str,
    prompts: Mapping[str, str],
) -> dict[str, str]:
    """Have the Orchestrator write the .jl files in *prompts*, each building on those before it.

    Returns the files, or {} if anything went wrong; the reason is logged.
    """
    folder = Path(config.path).expanduser()
    if not config.path or not (folder / "orchestrator").is_dir():
        logger.warning("AI Orchestrator not found: set experiment.orchestrator.path")
        return {}
    names = list(prompts)
    spec = {
        # The Orchestrator refuses more than 10,000 characters here; the prompts have it all.
        "description": description[:5000],
        "success_criteria": success_criteria,
        "language": "julia",
        "budget_usd": config.budget_usd,
        "max_seconds": config.timeout_sec,
        "files": [
            {"path": name, "prompt": prompts[name], "depends_on": names[:number]}
            for number, name in enumerate(names)
        ],
    }
    workspace = workspace.resolve()
    out = workspace / "files"
    out.mkdir(parents=True, exist_ok=True)
    for old in out.iterdir():  # of an earlier try
        if old.suffix == ".jl" or old.name == _REPORT:
            old.unlink()
    spec_path = workspace / "spec.json"
    spec_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False), encoding="utf-8")
    # Nobody watches this run: the budget and the time limit above are its bounds.
    env = {**orchestrator_env(config.api_key_env), "ORCH_NO_CHECKPOINT_ACK": "true"}
    command = [
        config.python or orchestrator_python(folder),
        "-m",
        "orchestrator.cli",
        "write-files",
        str(spec_path),
        "--output-dir",
        str(out),
    ]
    logger.info("AI Orchestrator writes %s (at most $%.2f)", ", ".join(names), config.budget_usd)
    problem = ""
    try:
        # The Orchestrator stops itself at max_seconds; this is for a process that hangs.
        with get_cost_tracker().reserve(config.budget_usd):
            done = _run_with_timeout(
                command, timeout_sec=config.timeout_sec + 60, cwd=folder, env=env
            )
        if done.returncode != 0:
            problem = f"exit code {done.returncode}: {done.stderr.strip()[-1000:]}"
    except subprocess.TimeoutExpired:
        problem = f"it did not finish within {config.timeout_sec + 60}s"
    except OSError as exc:
        problem = str(exc)
    _record_cost(out / _REPORT, config.budget_usd)
    files = {
        name: (out / name).read_text(encoding="utf-8", errors="replace")
        for name in names
        if (out / name).is_file()
    }
    if problem or len(files) < len(names):
        logger.warning("AI Orchestrator failed: %s", problem or "files are missing")
        return {}
    return files


def _record_cost(report: Path, budget_usd: float) -> None:
    """Add what the run cost to Berb's own count; the whole budget if it did not say."""
    try:
        cost = float(json.loads(report.read_text(encoding="utf-8"))["cost_usd"])
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("AI Orchestrator reported no cost; counting its budget, $%.2f", budget_usd)
        cost = budget_usd
    stage, phase = current_attribution()
    get_cost_tracker().record(
        CostEvent(
            timestamp=datetime.now(UTC),
            stage=stage,
            phase=phase,
            model="ai-orchestrator",
            provider="ai-orchestrator",
            cost_usd=cost,
            purpose="codegen",
        )
    )
