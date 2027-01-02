"""Numerical experiments in Julia: checks, sandbox, stage 10 and the code package."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from berb.adapters import AdapterBundle
from berb.config import ExperimentConfig, RCConfig, SandboxConfig
from berb.domains.detector import detect_domain
from berb.experiment import julia
from berb.experiment.sandbox import ExperimentSandbox
from berb.pipeline._io_helpers import _extract_multi_file_blocks
from berb.pipeline.experiment_repair import _extract_code_blocks, _load_experiment_code
from berb.pipeline.stage_impls import _julia_generation
from berb.pipeline.stage_impls._code_generation import _execute_code_generation
from berb.pipeline.stage_impls._execution import (
    _execute_experiment_run,
    _execute_iterative_refine,
)
from berb.pipeline.stage_impls._export import _package_code_release
from berb.pipeline.stages import StageStatus

needs_julia = pytest.mark.skipif(shutil.which("julia") is None, reason="Julia is not installed")
SANDBOX = ExperimentConfig(mode="sandbox", metric_key="lyapunov")

MAP = """
function step(p::Float64, x::Float64, k::Float64)
    p = mod2pi(p + k * sin(x))
    return p, mod2pi(x + p)
end
"""
MAIN = """
using Random, Printf
include("map.jl")

# lyapunov: the maximal Lyapunov exponent of the standard map, per iteration
function exponent(k::Float64, seed::Int, n::Int)
    rng = Random.Xoshiro(seed)
    p, x = 2pi * rand(rng), 2pi * rand(rng)
    dp, dx, total = 1.0, 0.0, 0.0
    for run in 1:n
        dp += k * cos(x) * dx
        dx += dp
        p, x = step(p, x, k)
        size = hypot(dp, dx)
        total += log(size)
        dp /= size
        dx /= size
    end
    return total / n
end

if ARGS == ["validate"]
    # Chirikov (1979): the exponent approaches ln(K/2) for large K.
    println("validation_error: ", abs(exponent(10.0, 1, 200_000) - log(5)) / log(5))
    exit()
end

for (name, k) in (("strong", 10.0), ("weak", 0.1)), seed in 1:3
    println("condition=$name seed=$seed lyapunov: ", exponent(k, seed, 100_000))
    flush(stdout)
end
"""
PROJECT = {"main.jl": MAIN, "map.jl": MAP}
# The structure and style that the rules ask for.
LAYERED = {
    "systems.jl": '''
"""Maps that can be studied, and the functions every indicator uses."""
module Systems

export AbstractMap, StandardMap, step_map, step_tangent

abstract type AbstractMap end

"""The Chirikov standard map with kick strength `k`."""
struct StandardMap{T <: Real} <: AbstractMap
    k::T
end

function step_map(map::StandardMap, p::Real, x::Real)
    p = mod2pi(p + map.k * sin(x))
    return p, mod2pi(x + p)
end

function step_tangent(map::StandardMap, x::Real, dp::Real, dx::Real)
    dp += map.k * cos(x) * dx
    return dp, dx + dp
end

end
''',
    "indicators.jl": '''
"""Chaos indicators for any `AbstractMap`."""
module Indicators

using Random: Xoshiro

using ..Systems: AbstractMap, step_map, step_tangent

"""The maximal Lyapunov exponent per iteration, from a random start."""
function lyapunov(map::AbstractMap, seed::Integer, iterations::Integer)
    iterations > 0 || throw(ArgumentError("iterations must be positive"))
    rng = Xoshiro(seed)
    p, x = 2pi * rand(rng), 2pi * rand(rng)
    dp, dx, total = 1.0, 0.0, 0.0
    for _ in 1:iterations
        dp, dx = step_tangent(map, x, dp, dx)
        p, x = step_map(map, p, x)
        size = hypot(dp, dx)
        total += log(size)
        dp, dx = dp / size, dx / size
    end
    return total / iterations
end

function lyapunov!(values::AbstractVector, map::AbstractMap, iterations::Integer)
    Threads.@threads for seed in eachindex(values)
        values[seed] = lyapunov(map, seed, iterations)
    end
    return values
end

end
''',
    "main.jl": """
include("systems.jl")
include("indicators.jl")

using .Indicators: lyapunov, lyapunov!
using .Systems: StandardMap

const ITERATIONS = 200_000
const SEEDS = 3

function main()
    if ARGS == ["validate"]
        # Chirikov (1979): the exponent approaches ln(K/2) for large K.
        known = log(5)
        error = abs(lyapunov(StandardMap(10.0), 1, ITERATIONS) - known) / known
        println("validation_error: $error")
        return
    end
    for (name, k) in (("strong", 10.0), ("weak", 0.1))
        values = lyapunov!(zeros(SEEDS), StandardMap(k), ITERATIONS)
        for (seed, value) in enumerate(values)
            println("condition=$name seed=$seed lyapunov: $value")
            flush(stdout)
        end
    end
end

main()
""",
}
VALIDATED = 'if ARGS == ["validate"]\n    println("validation_error: 0.001")\n    exit()\nend\n'


def _reply(files: dict[str, str]) -> str:
    return "\n\n".join(f"```filename:{name}\n{code}\n```" for name, code in files.items())


def _write(folder: Path, files: dict[str, str]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, code in files.items():
        (folder / name).write_text(code, encoding="utf-8")
    return folder


@pytest.mark.parametrize(
    ("topic", "entry"),
    [
        ("Weak chaos in Hamiltonian systems and the GALI indicator", "main.jl"),
        ("Finite element solvers for the Poisson partial differential equation", "main.jl"),
        ("Image classification with convolutional neural networks", "main.py"),
    ],
)
def test_numerical_domains_use_julia(topic: str, entry: str) -> None:
    assert detect_domain(topic=topic).entry_point == entry


@needs_julia
@pytest.mark.parametrize("files", [PROJECT, LAYERED], ids=["flat", "layered"])
def test_sandbox_runs_a_julia_project(tmp_path: Path, files: dict[str, str]) -> None:
    project = _write(tmp_path / "project", files)
    result = ExperimentSandbox(SandboxConfig(), tmp_path / "work").run_project(
        project, timeout_sec=120
    )
    assert result.returncode == 0, result.stderr
    # The exponent of the standard map approaches ln(K/2) for large K.
    assert result.metrics["strong/1/lyapunov"] == pytest.approx(1.609, abs=0.05)
    assert abs(result.metrics["weak/1/lyapunov"]) < 0.01


@needs_julia
def test_output_before_a_timeout_is_kept(tmp_path: Path) -> None:
    code = VALIDATED + 'println("condition=a seed=1 lyapunov: 0.5")\nflush(stdout)\nsleep(60)\n'
    result = ExperimentSandbox(SandboxConfig(), tmp_path / "work").run_project(
        _write(tmp_path / "project", {"main.jl": code}), timeout_sec=10
    )
    assert result.timed_out
    assert result.metrics["a/1/lyapunov"] == 0.5


@needs_julia
@pytest.mark.parametrize(
    ("validate", "message"),
    [
        ('println("validation_error: 0.4")', "the relative error is 0.4"),
        ('println("validation_error: NaN")', "the relative error is NaN"),
        ('println("validation_error: about 0")', "printed no line"),
        ('println("validation_error: small")', "the relative error is small"),
        ('error("no energy")', "no energy"),
        ("sleep(60)", "did not finish within 5s"),
    ],
)
def test_experiment_does_not_start_without_its_known_result(
    tmp_path: Path, validate: str, message: str
) -> None:
    code = (
        f'if ARGS == ["validate"]\n    {validate}\n    exit()\nend\n'
        'println("condition=a seed=1 lyapunov: 0.5")\n'
    )
    result = ExperimentSandbox(
        SandboxConfig(julia_validation_timeout_sec=5), tmp_path / "work"
    ).run_project(_write(tmp_path / "project", {"main.jl": code}))
    assert result.returncode != 0
    assert "known result was not reproduced" in result.stderr
    assert message in result.stderr
    assert not result.metrics
    # A repair can fix this, so it is a failed run and not a refused one.
    assert result.rejected_reason is None
    assert not result.timed_out


def test_validation_limits_reach_the_rules_and_come_from_the_config() -> None:
    config = RCConfig.from_dict(
        {
            "project": {"name": "t"},
            "research": {"topic": "t"},
            "runtime": {"timezone": "UTC"},
            "notifications": {"channel": "test"},
            "knowledge_base": {"backend": "markdown", "root": "kb"},
            "llm": {"base_url": "http://localhost", "api_key_env": "X", "primary_model": "m"},
            "experiment": {
                "sandbox": {
                    "julia_validation_tolerance": 0.02,
                    "julia_validation_timeout_sec": 77,
                }
            },
        },
        check_paths=False,
    )
    rules = julia.rules(config.experiment)
    assert "at most 77 seconds" in rules
    assert "above 0.02" in rules


@needs_julia
@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("x = )", "ParseError"),
        ("run(`ls`)", "@cmd"),
        ('c = Base.Cmd(["ls"])', "Cmd"),
        ("r = Base.eval", "eval"),
        ('getproperty(Base, Symbol("ru" * "n"))', "`Base` may not be used as a value"),
        ("@ccall getpid()::Cint", "ccall"),
        ('rm("x"; recursive = true)', "rm"),
        ('Base.Filesystem.rm("x")', "rm"),
        ('println("$(ENV["HOME"])")', "ENV"),
        ("using Flux", "Flux"),
        ("import Sockets: connect", "Sockets"),
        ('include("../secret.jl")', "include"),
        ("include(joinpath(pwd(), ARGS[1]))", "include"),
        ('Base.include(@__MODULE__, "/etc/x.jl")', "include"),
        ("simpson(fl, f1, fu) = fl + 4f1 + fu", "4 * f1"),
    ],
)
def test_bad_code_is_refused_unrun(tmp_path: Path, code: str, message: str) -> None:
    project = _write(tmp_path / "project", {"main.jl": f'println("ran: 1")\n{code}\n'})
    result = ExperimentSandbox(SandboxConfig(), tmp_path / "work").run_project(project)
    assert result.rejected_reason is not None
    assert message in result.rejected_reason
    assert "line 2" in result.rejected_reason
    assert not result.metrics


@needs_julia
def test_ordinary_julia_passes_the_check() -> None:
    code = '''
"""Docstring with `code` and run."""
module Maps
import Base: show, +
using Base.Threads: @threads
using LinearAlgebra, Statistics
export advance
struct Orbit{T<:Real}
    x::Vector{T}
end
advance(o::Orbit) = Orbit(o.x .+ 1)
end
using .Maps
import .Maps: Orbit
cp = 1.0
small = Float32[1f0, 2.5f0, 1f-3]
Base.@kwdef struct Settings
    n::Int = 3
end
totals = zeros(3)
Threads.@threads for run in 1:3
    totals[run] = cp * sum(abs2, (1.0, run)')
end
'''
    checks = julia.check_files({"main.jl": code}, SANDBOX)
    assert checks["main.jl"].issues == []


def test_missing_julia_is_explained(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    assert "was not found" in (julia.unavailable(SANDBOX) or "")
    result = ExperimentSandbox(SandboxConfig(), tmp_path / "work").run_project(
        _write(tmp_path / "project", PROJECT)
    )
    assert "julialang.org" in (result.rejected_reason or "")


def test_only_the_local_sandbox_runs_julia() -> None:
    assert "mode: sandbox" in (julia.unavailable(ExperimentConfig(mode="docker")) or "")


def test_replies_with_julia_files_are_read() -> None:
    assert _extract_multi_file_blocks(_reply(PROJECT)).keys() == PROJECT.keys()
    assert _extract_multi_file_blocks("```julia filename:a.jl\nx = 1\n```") == {"main.jl": "x = 1"}
    assert _extract_code_blocks("```julia main.jl\nx = 1\n```") == {"main.jl": "x = 1"}


class _LLM:
    """Answers stage 10's prompts in order and keeps them."""

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.tasks: list[object] = []

    def chat(self, messages: list[dict[str, str]], **options: object) -> SimpleNamespace:
        self.prompts.append(messages[-1]["content"])
        self.tasks.append(options.get("task"))
        return SimpleNamespace(
            content=self.replies.pop(0), model="m", finish_reason="stop", truncated=False
        )


def _config(tmp_path: Path) -> RCConfig:
    config = RCConfig.from_dict(
        {
            "project": {"name": "t", "mode": "full-auto"},
            "research": {"topic": "Chaos indicators for the standard map"},
            "runtime": {"timezone": "UTC"},
            "notifications": {"channel": "test"},
            "knowledge_base": {"backend": "markdown", "root": str(tmp_path / "kb")},
            "llm": {"base_url": "http://localhost", "api_key_env": "X", "primary_model": "m"},
        },
        check_paths=False,
    )
    return replace(config, experiment=SANDBOX)


def _stage_10(tmp_path: Path, llm: _LLM):
    config = _config(tmp_path)
    _write(tmp_path / "stage-09", {"exp_plan.yaml": "conditions: [strong, weak]\n"})
    stage_dir = tmp_path / "stage-10"
    stage_dir.mkdir()
    result = _execute_code_generation(
        stage_dir,
        tmp_path,
        config,
        AdapterBundle(),
        llm=llm,  # type: ignore[arg-type]
    )
    return stage_dir, result


@needs_julia
def test_stage_10_repairs_reviews_and_writes_the_project(tmp_path: Path) -> None:
    fault = json.dumps({"tests_the_plan": True, "problems": ["map.jl: wrong sign"]})
    llm = _LLM(
        _reply({**PROJECT, "map.jl": MAP.replace("end", "", 1)}),
        _reply({"map.jl": MAP.replace("+ k", "- k")}),
        fault,
        _reply({"map.jl": MAP}),
        json.dumps({"tests_the_plan": True, "problems": []}),
    )
    stage_dir, result = _stage_10(tmp_path, llm)
    assert result.status is StageStatus.DONE, result.error
    assert "ParseError" in llm.prompts[1]
    assert "wrong sign" in llm.prompts[3]
    assert llm.tasks == [None, None, "code_review", None, "code_review"]
    written = {p.name: p.read_text(encoding="utf-8") for p in (stage_dir / "experiment").iterdir()}
    assert written.keys() == PROJECT.keys()
    assert "+ k" in written["map.jl"]
    assert _load_experiment_code(tmp_path) == written


@needs_julia
def test_stage_10_repairs_a_project_that_gets_the_known_result_wrong(tmp_path: Path) -> None:
    # Twice the kick in the tangent map gives ln(K) instead of ln(K/2).
    llm = _LLM(
        _reply({**PROJECT, "main.jl": MAIN.replace("dp += k", "dp += 2k")}),
        _reply({"main.jl": MAIN}),
        json.dumps({"tests_the_plan": True, "problems": []}),
    )
    stage_dir, result = _stage_10(tmp_path, llm)
    assert result.status is StageStatus.DONE, result.error
    assert "known result was not reproduced" in llm.prompts[1]
    assert "+= 2k" not in (stage_dir / "experiment" / "main.jl").read_text("utf-8")


def _known_result(right: bool, tests_the_method: bool) -> str:
    known = {"right": right, "tests_the_method": tests_the_method, "why": "use ln(K/2)"}
    return json.dumps({"tests_the_plan": True, "known_result": known, "problems": []})


def _without_julia(monkeypatch: pytest.MonkeyPatch) -> None:
    """The review loop alone: the checks that run Julia find nothing."""
    monkeypatch.setattr(julia, "unavailable", lambda _experiment: None)
    monkeypatch.setattr(_julia_generation, "_problems", lambda _files, _config: "")


@pytest.mark.parametrize("verdict", [(False, True), (True, False)])
def test_stage_10_replaces_a_known_result_the_reviewer_rejects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: tuple[bool, bool]
) -> None:
    _without_julia(monkeypatch)
    better = MAIN.replace("200_000", "300_000")
    llm = _LLM(
        _reply(PROJECT),
        _known_result(*verdict),
        _reply({"main.jl": better}),
        _known_result(True, True),
    )
    stage_dir, result = _stage_10(tmp_path, llm)
    assert result.status is StageStatus.DONE, result.error
    assert "use ln(K/2)" in llm.prompts[2]
    assert "300_000" in (stage_dir / "experiment" / "main.jl").read_text("utf-8")
    review = json.loads((stage_dir / "julia_review.json").read_text("utf-8"))
    assert review["reviewed_by"] == "m"


def test_stage_10_fails_if_a_rejected_known_result_cannot_be_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_julia(monkeypatch)
    answers = iter([""])  # the first version passes, every fix breaks the checks
    monkeypatch.setattr(_julia_generation, "_problems", lambda *_: next(answers, "broken"))
    fixes = [_reply({"main.jl": MAIN})] * (1 + _julia_generation._MAX_REPAIRS)
    _, result = _stage_10(tmp_path, _LLM(_reply(PROJECT), _known_result(False, True), *fixes))
    assert result.status is StageStatus.FAILED
    assert "known result" in (result.error or "")


@pytest.mark.parametrize("reply", ["I cannot do that.", _reply({"main.jl": MAIN})])
def test_a_reply_that_changes_nothing_is_no_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: str
) -> None:
    _without_julia(monkeypatch)
    review = json.dumps({"tests_the_plan": False, "problems": ["main.jl: not the plan"]})
    _, result = _stage_10(tmp_path, _LLM(_reply(PROJECT), review, reply))
    assert result.status is StageStatus.FAILED
    assert "does not test the plan" in (result.error or "")


def test_stage_10_asks_again_if_the_review_has_no_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_julia(monkeypatch)
    llm = _LLM(_reply(PROJECT), "no JSON", _known_result(True, True))
    _, result = _stage_10(tmp_path, llm)
    assert result.status is StageStatus.DONE, result.error
    assert llm.replies == []


@needs_julia
def test_stage_10_fails_if_the_project_stays_broken(tmp_path: Path) -> None:
    broken = _reply({"main.jl": "f(x = "})
    _, result = _stage_10(tmp_path, _LLM(*[broken] * (1 + _julia_generation._MAX_REPAIRS)))
    assert result.status is StageStatus.FAILED
    assert "ParseError" in (result.error or "")


@needs_julia
def test_stage_13_fails_if_there_is_still_no_result(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config = replace(config, experiment=replace(SANDBOX, max_iterations=1, time_budget_sec=120))
    crashing = MAIN.replace("exponent(k, seed, 100_000)", "exponnt(k, seed, 100_000)")
    _write(tmp_path / "stage-10" / "experiment", {**PROJECT, "main.jl": crashing})
    (tmp_path / "stage-13").mkdir()
    result = _execute_iterative_refine(
        tmp_path / "stage-13",
        tmp_path,
        config,
        AdapterBundle(),
        llm=_LLM(*[_reply({"main.jl": crashing})] * 2),  # type: ignore[arg-type]
    )
    assert result.status is StageStatus.FAILED
    assert "gave no" in (result.error or "")


@needs_julia
def test_stages_12_and_13_run_and_fix_julia(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config = replace(config, experiment=replace(SANDBOX, max_iterations=1, time_budget_sec=120))
    crashing = MAIN.replace("exponent(k, seed, 100_000)", "exponnt(k, seed, 100_000)")
    _write(tmp_path / "stage-10" / "experiment", {**PROJECT, "main.jl": crashing})
    (tmp_path / "stage-12").mkdir()
    (tmp_path / "stage-13").mkdir()
    _execute_experiment_run(tmp_path / "stage-12", tmp_path, config, AdapterBundle())
    run = json.loads((tmp_path / "stage-12" / "runs" / "run-1.json").read_text("utf-8"))
    assert run["status"] == "failed"
    assert "exponnt" in run["stderr"]

    llm = _LLM(_reply({"main.jl": crashing}), _reply({"main.jl": MAIN}))
    _execute_iterative_refine(
        tmp_path / "stage-13",
        tmp_path,
        config,
        AdapterBundle(),
        llm=llm,  # type: ignore[arg-type]
    )
    assert "exponnt" in llm.prompts[1]
    assert all("JULIA RULES" in prompt for prompt in llm.prompts)
    assert not any("IMPORT ALLOWLIST" in prompt for prompt in llm.prompts)
    final = tmp_path / "stage-13" / "experiment_final"
    assert (final / "main.jl").read_text("utf-8").strip() == MAIN.strip()
    assert (final / "map.jl").exists()
    log = json.loads((tmp_path / "stage-13" / "refinement_log.json").read_text("utf-8"))
    assert log["iterations"][0]["sandbox_after_fix"]["returncode"] == 0


def test_code_package_says_how_to_run_julia(tmp_path: Path) -> None:
    _write(tmp_path / "stage-13" / "experiment_final", PROJECT)
    stage_dir = tmp_path / "stage-22"
    assert _package_code_release(stage_dir, tmp_path, "# Title") == ["code/"]
    assert "julia --threads=auto main.jl" in (stage_dir / "code" / "README.md").read_text("utf-8")
    assert (stage_dir / "code" / "map.jl").exists()
    assert not (stage_dir / "code" / "requirements.txt").exists()
