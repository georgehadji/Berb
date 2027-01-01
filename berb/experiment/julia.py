"""Julia projects: how generated numerical experiments in Julia are checked and started.

A domain profile whose ``entry_point`` is ``main.jl`` makes stage 10 write Julia. From
there on a project is Julia if it holds a ``main.jl``.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path

from berb.config import ExperimentConfig
from berb.experiment.validator import CodeValidation, ValidationIssue

JULIA_MAIN = "main.jl"
SOURCE_SUFFIXES = (".py", ".jl")
INSTALL_HELP = "Install Julia from https://julialang.org/downloads/ and put it on PATH"

# Part of every Julia installation.
STDLIB = (
    "Dates",
    "DelimitedFiles",
    "LinearAlgebra",
    "Printf",
    "Random",
    "SparseArrays",
    "Statistics",
    "Test",
)

_CHECKER = Path(__file__).with_name("julia_check.jl")
_CHECK_TIMEOUT_SEC = 120

_RULES = """
JULIA RULES (they override anything above that says otherwise):
- The whole project is Julia 1.10 or newer: .jl files only, each in a ```filename:xxx.jl block.
  `main.jl` is the entry point and loads the others with include("xxx.jl").
- No Python, no Project.toml, and no results.json: the printed lines are the results.
- Allowed packages: {packages}. Nothing else is installed.
- Put the work in functions with concrete argument types; no untyped globals in hot loops;
  preallocate and update arrays in place. Run independent orbits or parameters in parallel with
  Threads.@threads, each iteration writing only to its own index.
- Seed every random generator: Random.Xoshiro(seed).
- No shell commands, eval, ccall, ENV, downloads, or deleting, moving or copying files.
- Print every result on a line of its own, without @info, and flush(stdout) after it:
  println("condition=$name seed=$seed {metric}: $value")
"""


def entry_point(names: Iterable[str]) -> str:
    """The file that starts a project made of *names*."""
    return JULIA_MAIN if JULIA_MAIN in set(names) else "main.py"


def read_sources(project: Path) -> dict[str, str]:
    """The Python and Julia source files directly in *project*."""
    return {
        p.name: p.read_text(encoding="utf-8", errors="replace")
        for p in sorted(project.glob("*"))
        if p.suffix in SOURCE_SUFFIXES
    }


def rules(experiment: ExperimentConfig) -> str:
    """What a prompt must say for the reply to pass the checks and give results."""
    packages = ", ".join((*STDLIB, *experiment.sandbox.julia_packages))
    return _RULES.replace("{packages}", packages).replace("{metric}", experiment.metric_key)


def adapt_prompt(
    system: str, user: str, files: Mapping[str, str], experiment: ExperimentConfig
) -> tuple[str, str]:
    """Turn a prompt written for Python projects into one for *files*, if those are Julia."""
    if JULIA_MAIN not in files:
        return system, user
    system = system.replace("Python", "Julia").replace("xxx.py", "xxx.jl")
    return system, user + "\n" + rules(experiment)


def unavailable(experiment: ExperimentConfig) -> str | None:
    """Why this configuration cannot run Julia, or None."""
    if experiment.mode != "sandbox":
        return (
            f"Experiments in this field are written in Julia, which runs only with "
            f"experiment.mode: sandbox (now: {experiment.mode})"
        )
    if shutil.which("julia") is None:
        return (
            f"Experiments in this field are written in Julia, which was not found. {INSTALL_HELP}"
        )
    return None


def command(script: Path) -> list[str]:
    return [
        shutil.which("julia") or "julia",
        "--startup-file=no",
        "--color=no",
        "--threads=auto",
        str(script),
    ]


def check_project(
    project: Path, *, import_policy: str, packages: Iterable[str]
) -> dict[str, CodeValidation]:
    """Syntax, import and safety problems per ``.jl`` file, found by Julia's own parser."""
    from berb.experiment.sandbox import safe_subprocess_env

    validations = {p.name: CodeValidation() for p in sorted(project.glob("*.jl"))}
    main = validations.setdefault(JULIA_MAIN, CodeValidation())
    try:
        done = subprocess.run(
            [*command(_CHECKER), str(project), import_policy, *STDLIB, *packages],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_CHECK_TIMEOUT_SEC,
            env=safe_subprocess_env(),
            check=False,
        )
        failure = done.stderr[:500] if done.returncode else ""
        records = done.stdout.splitlines()
    except FileNotFoundError:
        failure, records = f"Julia was not found. {INSTALL_HELP}", []
    except subprocess.TimeoutExpired:
        failure, records = f"no answer within {_CHECK_TIMEOUT_SEC}s", []
    if failure:
        main.issues.append(ValidationIssue("error", "check", f"Julia check failed: {failure}"))
    for record in records:
        name, category, line, message = record.split("\t", 3)
        validations[name].issues.append(ValidationIssue("error", category, message, int(line)))
    return validations


def check_files(
    files: Mapping[str, str], experiment: ExperimentConfig
) -> dict[str, CodeValidation]:
    """`check_project` for files that are not on disk yet."""
    with tempfile.TemporaryDirectory(prefix="berb-julia-", ignore_cleanup_errors=True) as tmp:
        for name, code in files.items():
            if name.endswith(".jl"):
                (Path(tmp) / name).write_text(code, encoding="utf-8")
        return check_project(
            Path(tmp),
            import_policy=experiment.sandbox.import_policy,
            packages=experiment.sandbox.julia_packages,
        )


def rejection(project: Path, *, import_policy: str, packages: Iterable[str]) -> str | None:
    """The first problem that must keep *project* from running, or None."""
    for name, validation in check_project(
        project, import_policy=import_policy, packages=packages
    ).items():
        for issue in validation.errors:
            return f"Julia check rejected {name} line {issue.line or '?'}: {issue.message}"
    return None
