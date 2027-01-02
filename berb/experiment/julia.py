"""Julia projects: how generated numerical experiments in Julia are checked and started.

A domain profile whose ``entry_point`` is ``main.jl`` makes stage 10 write Julia. From
there on a project is Julia if it holds a ``main.jl``.
"""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path

from berb.config import ExperimentConfig, SandboxConfig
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

# `julia main.jl validate` only reproduces a known result; any other start does the experiment.
VALIDATE = "validate"
_VALIDATION_ERROR = re.compile(r"^validation_error:\s*(\S+)\s*$", re.MULTILINE)

# Chooses GPU or CPU. Berb supplies it to every project that includes it, always this version.
DEVICE_FILE = "device.jl"
_DEVICE = Path(__file__).with_name("julia_device.jl")
GPU_PACKAGE = "CUDA"
GPU_INSTALL = f"""julia -e 'import Pkg; Pkg.add("{GPU_PACKAGE}")'"""

_CHECKER = Path(__file__).with_name("julia_check.jl")
_CHECK_TIMEOUT_SEC = 120

# Structure and style follow the sources George chose on 2027-01-02:
# https://docs.sciml.ai/SciMLStyle/stable/ and
# https://discourse.julialang.org/t/best-practices-for-structuring-larger-projects/2652/2
_RULES = """
JULIA RULES (they override anything above that says otherwise):
- The whole project is Julia 1.10 or newer: .jl files only, each in a ```filename:xxx.jl block.
  `main.jl` is the entry point and loads the others with include("xxx.jl").
- No Python, no Project.toml, and no results.json: the printed lines are the results.
- Allowed packages: {packages}. Nothing else is installed.
- Architecture: a functional core with a thin shell. Equations, steps and indicators are pure
  functions of immutable structs. Only main.jl reads ARGS and prints; an analysis module computes
  statistics and returns them. Choose for each module the simplest design that fits its job:
  multiple dispatch on a small type for what can be exchanged (system, integrator, indicator), a
  struct for a set of parameters, a running accumulator for statistics, a plain function for the
  rest. No type, layer or option that the plan does not use.
- Structure: one file defines the shared types and the functions every part uses (the base); each
  other file adds one thing on top of it, such as an integrator, an indicator or the analysis, and
  reaches a system only through those functions, so that a new system is a new type with its
  methods. Each file except main.jl holds exactly one module. main.jl includes every file once,
  the base first; no other file calls include. Write `using ..Systems: f` for another module's
  names, and in main.jl `using .Systems: f`. Very small projects need only main.jl.
- Style (SciML): 4 spaces, lines up to 92 characters; snake_case functions and variables, CamelCase
  types and modules, UPPER_CASE constants; `!` ends the name of a function that changes an
  argument, and that argument comes first; `for i in 1:n`; a semicolon before keyword arguments.
  A short docstring for each type and main function says what it computes and in which units.
- Write every product with `*`: `4f1` is the number 40 and `2e3` is 2000, not 4 * f1 and 2 * e3.
- One function does one thing. Physical and numerical choices (step, tolerance, number of
  iterations) are arguments or constants at the top, never numbers buried in the code.
- Fast and safe: type-stable functions, general argument types (Real, AbstractVector), concrete or
  parametric struct fields, no globals except const. Either update preallocated arrays in place or
  return new values, not both. Create arrays with zeros or fill, loop with eachindex, and do not
  use @inbounds. Check inputs at the start and throw an ArgumentError; no try/catch that hides a
  failure.
- GPU first, CPU otherwise: compute everything that consists of many independent items (orbits,
  initial conditions, parameter values, grid cells) through `{device_file}`. Berb supplies that file:
  never write or change it, include it first, and take names with `using ..Device: f`. It uses the
  GPU if there is one and otherwise all CPU threads, and prints which; never ask or assume which.
  - device_iterate(f, states, steps): applies one step `f(state)` `steps` times to every state.
    Use it for long iterations; never put a long loop inside device_map, because the system stops
    long GPU calls. An orbit that is finished returns its state unchanged.
  - device_map(f, a, b...) gives a new array of f(a[i], b[i]...), device_map!(f, results, a...)
    fills one, device_array(x) copies to the device, Array(x) copies back.
  - next_random(generator) gives (uniform number, next generator) for noise inside a step: keep the
    UInt64 in the state. wrap_angle(x) replaces mod2pi inside a step.
  - `f` works on one item and must compile for a GPU: it takes and returns one concrete type of
    plain data (numbers, tuples, immutable structs of these) and changes nothing. Inside it no
    Array, String, printing, throw, rand, Dict, or global that is not const. It may use numbers,
    plain structs and device arrays from the function around it. Check inputs before the call.
  - Put all conditions and seeds that take the same steps into one array of states, in all tens of
    thousands of items or more: with 1,000 a laptop GPU was slower than its 24 CPU threads, with
    100,000 twice as fast. Never index a device array in a loop; move whole arrays, rarely.
  - Use Float64; chaotic orbits need it. GPU and CPU round differently, so single chaotic orbits
    differ between them: results are statistics over many orbits.
- CPU: work that is one long chain, or too small to gain from a GPU, stays ordinary Julia, and a
  comment says why. If its parts are independent, use Threads.@threads, each iteration writing only
  to its own index.
- Memory: at most {memory} MB, on the GPU too. Keep the current state and running sums, never whole
  trajectories, unless the plan needs them. Estimate sizes before allocating and work in batches if
  they do not fit. Reuse arrays inside loops, use @view for slices, and let the first index vary
  fastest.
- Seed every random generator: Random.Xoshiro(seed). Draw initial conditions on the CPU with it.
- No shell commands, eval, ccall, ENV, downloads, or deleting, moving or copying files.
- `julia main.jl validate` (ARGS == ["validate"]) must only reproduce one result that is known from
  theory or the literature and is not zero, in at most {validation_time} seconds, then exit. It
  calls the same functions as the experiment, never copies of them. It prints
  println("validation_error: $e") with e = abs(computed - known) / abs(known), and a comment names
  the source of the known value. The experiment does not start if e is above {tolerance}.
  Without that argument, main.jl runs the experiment and prints no validation_error line.
- Print every result on a line of its own, without @info, and flush(stdout) after it:
  println("condition=$name seed=$seed {metric}: $value")
- Print as results also what the paper will quote about them: derived constants (frequencies,
  strengths, time limits), the number of orbits, and each interval and ratio. The paper may not
  state a number that no line contains.
- After the results print one line for each hypothesis, println("verdict: ..."), with the numbers
  compared, the limit and supported, refuted or undecided, computed by the rule of the plan. Print
  println("note: ...") for what a reader must know to judge the results, such as cases left out.
- If the plan has `checks`, compute the quantity of each one and print println("check: $name = $value")
  with its name from the plan and the number alone. Do not judge it: the limit is compared later.
  Never print a value that was not computed; leave the line out instead.
"""


def with_device(files: Mapping[str, str]) -> dict[str, str]:
    """*files* with Berb's own ``device.jl`` if the project uses it, and without any other."""
    own = {name: code for name, code in files.items() if name != DEVICE_FILE}
    if JULIA_MAIN in own and any(f'"{DEVICE_FILE}"' in code for code in own.values()):
        own[DEVICE_FILE] = _DEVICE.read_text(encoding="utf-8")
    return own


def install_device(project: Path) -> None:
    """Make the ``device.jl`` in *project* the one `with_device` gives it."""
    (project / DEVICE_FILE).unlink(missing_ok=True)
    code = read_sources(project).get(DEVICE_FILE)
    if code is not None:
        (project / DEVICE_FILE).write_text(code, encoding="utf-8")


def gpu_advice() -> str | None:
    """What keeps Julia from using this computer's NVIDIA GPU, or None."""
    from berb.experiment.sandbox import safe_subprocess_env
    from berb.hardware import detect_hardware

    hardware = detect_hardware()
    if hardware.gpu_type != "cuda" or shutil.which("julia") is None:
        return None
    try:
        done = subprocess.run(
            [
                shutil.which("julia") or "julia",
                "--startup-file=no",
                "-e",
                f'exit(Base.find_package("{GPU_PACKAGE}") === nothing ? 3 : 0)',
            ],
            capture_output=True,
            timeout=_CHECK_TIMEOUT_SEC,
            env=safe_subprocess_env(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 3:
        return None
    return (
        f"Julia experiments run on the CPU although this computer has an {hardware.gpu_name}: the "
        f"Julia package {GPU_PACKAGE} is missing. Install it with: {GPU_INSTALL}"
    )


def entry_point(names: Iterable[str]) -> str:
    """The file that starts a project made of *names*."""
    return JULIA_MAIN if JULIA_MAIN in set(names) else "main.py"


def read_sources(project: Path) -> dict[str, str]:
    """The Python and Julia source files directly in *project*, with Berb's ``device.jl``."""
    return with_device(
        {
            p.name: p.read_text(encoding="utf-8", errors="replace")
            for p in sorted(project.glob("*"))
            if p.suffix in SOURCE_SUFFIXES
        }
    )


def rules(experiment: ExperimentConfig) -> str:
    """What a prompt must say for the reply to pass the checks and give results."""
    packages = ", ".join((*STDLIB, *experiment.sandbox.julia_packages))
    values = {
        "{packages}": packages,
        "{device_file}": DEVICE_FILE,
        "{memory}": str(experiment.sandbox.max_memory_mb),
        "{metric}": experiment.metric_key,
        "{validation_time}": str(experiment.sandbox.julia_validation_timeout_sec),
        "{tolerance}": str(experiment.sandbox.julia_validation_tolerance),
    }
    text = _RULES
    for name, value in values.items():
        text = text.replace(name, value)
    return text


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


def command(script: Path, *args: str) -> list[str]:
    return [
        shutil.which("julia") or "julia",
        "--startup-file=no",
        "--color=no",
        "--threads=auto",
        str(script),
        *args,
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
            [*command(_CHECKER), str(project), DEVICE_FILE, import_policy, *STDLIB, *packages],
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


def known_result_problem(project: Path, sandbox: SandboxConfig) -> str | None:
    """Why *project* must not do its experiment yet, or None if it reproduces its known result.

    This runs the project, so it must have passed `check_project` first.
    """
    from berb.experiment.sandbox import _run_with_timeout, safe_subprocess_env

    failed = f"The known result was not reproduced (`julia {JULIA_MAIN} {VALIDATE}`): "
    limit = sandbox.julia_validation_timeout_sec
    try:
        done = _run_with_timeout(
            command(project / JULIA_MAIN, VALIDATE),
            timeout_sec=limit,
            cwd=project,
            env=safe_subprocess_env(),
        )
    except subprocess.TimeoutExpired:
        return f"{failed}it did not finish within {limit}s"
    if done.returncode != 0:
        return f"{failed}it stopped with an error\n{done.stderr[:3000]}"
    printed = _VALIDATION_ERROR.findall(done.stdout)
    if not printed:
        return f"{failed}it printed no line `validation_error: <number>`"
    try:
        error = abs(float(printed[-1]))
    except ValueError:
        error = math.nan
    # `not <=` also refuses NaN.
    if not error <= sandbox.julia_validation_tolerance:
        return (
            f"{failed}the relative error is {printed[-1]}, and at most "
            f"{sandbox.julia_validation_tolerance} is allowed"
        )
    return None


def known_result_problem_in(files: Mapping[str, str], sandbox: SandboxConfig) -> str | None:
    """`known_result_problem` for files that are not on disk yet."""
    with tempfile.TemporaryDirectory(prefix="berb-julia-", ignore_cleanup_errors=True) as tmp:
        for name, code in with_device(files).items():
            (Path(tmp) / name).write_text(code, encoding="utf-8")
        return known_result_problem(Path(tmp), sandbox)
