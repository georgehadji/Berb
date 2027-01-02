"""AI Orchestrator as the first writer of a Julia project, with a stand-in for its program."""

from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from berb.config import ExperimentConfig, OrchestratorConfig, _parse_experiment_config
from berb.experiment import julia_review
from berb.llm.cost_tracker import get_cost_tracker
from berb.pipeline import orchestrator_bridge
from berb.pipeline.stages import StageStatus
from tests import test_berb_julia as stage_10

needs_julia = pytest.mark.skipif(shutil.which("julia") is None, reason="Julia is not installed")
PROMPTS = {"map.jl": "the map", "main.jl": "the program"}

# Answers `write-files SPEC --output-dir OUT` and keeps what it was given.
_PROGRAM = """
import json, os, pathlib, sys, time
command, spec, _, out = sys.argv[1:5]
here, out = pathlib.Path.cwd(), pathlib.Path(out)
(here / "seen.json").write_text(json.dumps(
    {"command": command, "spec": json.loads(pathlib.Path(spec).read_text("utf-8")),
     "env": dict(os.environ)}))
behaviour = json.loads((here / "behaviour.json").read_text("utf-8"))
time.sleep(behaviour.get("sleep", 0))
for name, code in behaviour["files"].items():
    (out / name).write_text(code, encoding="utf-8")
if "cost" in behaviour:
    (out / "write-files-report.json").write_text(json.dumps({"cost_usd": behaviour["cost"]}))
sys.exit(behaviour.get("exit", 0))
"""


def _orchestrator(folder: Path, **behaviour: object) -> OrchestratorConfig:
    (folder / "orchestrator").mkdir(parents=True)
    (folder / "orchestrator" / "__init__.py").write_text("", encoding="utf-8")
    (folder / "orchestrator" / "cli.py").write_text(_PROGRAM, encoding="utf-8")
    (folder / "behaviour.json").write_text(json.dumps(behaviour), encoding="utf-8")
    return OrchestratorConfig(enabled=True, path=str(folder), timeout_sec=20)


def _write(config: OrchestratorConfig, tmp_path: Path) -> dict[str, str]:
    return orchestrator_bridge.write_files(
        config,
        tmp_path / "work",
        description="d" * 20_000,
        success_criteria="it runs",
        prompts=PROMPTS,
    )


@pytest.fixture(autouse=True)
def _own_costs():
    get_cost_tracker().reset()
    yield
    get_cost_tracker().reset()


def test_off_by_default_and_read_from_the_config() -> None:
    assert ExperimentConfig().orchestrator.enabled is False
    assert _parse_experiment_config({}).orchestrator == OrchestratorConfig()
    data = {"enabled": True, "path": "/o", "budget_usd": 0.2, "timeout_sec": 9, "python": "py"}
    parsed = _parse_experiment_config({"orchestrator": data}).orchestrator
    assert parsed == OrchestratorConfig(**data)


def test_gets_the_files_and_passes_only_its_own_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "its-key")
    monkeypatch.setenv("TAVILY_API_KEY", "not-its-key")
    config = _orchestrator(
        tmp_path / "o", files={"map.jl": "a", "main.jl": "b", "extra.jl": "c"}, cost=0.07
    )
    assert _write(config, tmp_path) == {"map.jl": "a", "main.jl": "b"}
    seen = json.loads((tmp_path / "o" / "seen.json").read_text("utf-8"))
    assert seen["command"] == "write-files"
    assert seen["spec"]["files"] == [
        {"path": "map.jl", "prompt": "the map", "depends_on": []},
        {"path": "main.jl", "prompt": "the program", "depends_on": ["map.jl"]},
    ]
    assert seen["spec"]["budget_usd"] == 0.5
    assert len(seen["spec"]["description"]) <= 10_000
    assert seen["env"]["OPENROUTER_API_KEY"] == "its-key"
    assert "TAVILY_API_KEY" not in seen["env"]
    assert get_cost_tracker().total_usd() == pytest.approx(0.07)


@pytest.mark.parametrize(
    ("behaviour", "cost"),
    [
        ({"files": {"map.jl": "a", "main.jl": "b"}, "exit": 1, "cost": 0.1}, 0.1),
        ({"files": {"map.jl": "a"}, "cost": 0.1}, 0.1),
        ({"files": {}, "exit": 1}, 0.5),  # it did not say: count the whole budget
    ],
)
def test_a_failed_run_gives_no_files_but_counts_its_cost(
    tmp_path: Path, behaviour: dict[str, object], cost: float
) -> None:
    assert _write(_orchestrator(tmp_path / "o", **behaviour), tmp_path) == {}
    assert get_cost_tracker().total_usd() == pytest.approx(cost)


def test_a_run_that_hangs_is_stopped(tmp_path: Path) -> None:
    config = replace(_orchestrator(tmp_path / "o", files={}, sleep=60), timeout_sec=-58)
    assert _write(config, tmp_path) == {}


def test_files_of_an_earlier_try_are_not_taken(tmp_path: Path) -> None:
    config = _orchestrator(tmp_path / "o", files={"map.jl": "a", "main.jl": "b"}, cost=0)
    assert _write(config, tmp_path)
    (tmp_path / "o" / "behaviour.json").write_text('{"files": {}, "cost": 0}', encoding="utf-8")
    assert _write(config, tmp_path) == {}


@pytest.mark.parametrize("path", ["", "missing"])
def test_without_the_program_nothing_is_run_or_counted(tmp_path: Path, path: str) -> None:
    config = OrchestratorConfig(enabled=True, path=str(tmp_path / path) if path else "")
    assert _write(config, tmp_path) == {}
    assert get_cost_tracker().total_usd() == 0


def test_uses_the_python_of_the_programs_own_environment(tmp_path: Path) -> None:
    assert orchestrator_bridge.orchestrator_python(tmp_path) == sys.executable
    own = tmp_path / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    own.parent.mkdir(parents=True)
    own.write_text("", encoding="utf-8")
    assert orchestrator_bridge.orchestrator_python(tmp_path) == str(own)


# The profile of this topic names these files; only some of them matter here.
_DRAFT = {
    "config.jl": "# none\n",
    "system.jl": stage_10.MAP,
    "integrator.jl": "# none\n",
    "indicators.jl": "# none\n",
    "main.jl": stage_10.MAIN.replace("map.jl", "system.jl"),
}
_APPROVED = json.dumps({"tests_the_plan": True, "problems": []})


def _stage_10(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, llm, config: OrchestratorConfig):
    sandboxed = replace(stage_10.SANDBOX, orchestrator=config)
    monkeypatch.setattr(stage_10, "SANDBOX", sandboxed)
    return stage_10._stage_10(tmp_path, llm)


@needs_julia
def test_stage_10_checks_and_reviews_the_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _orchestrator(tmp_path / "o", files=_DRAFT, cost=0)
    llm = stage_10._LLM(_APPROVED)
    stage_dir, result = _stage_10(tmp_path, monkeypatch, llm, config)
    assert result.status is StageStatus.DONE, result.error
    assert len(llm.prompts) == 1  # only the review: Berb wrote nothing itself
    assert "Review this Julia project" in llm.prompts[0]
    assert {p.name for p in (stage_dir / "experiment").iterdir()} == _DRAFT.keys()
    assert "AI Orchestrator" in (stage_dir / "experiment_spec.md").read_text("utf-8")
    files = json.loads((tmp_path / "o" / "seen.json").read_text("utf-8"))["spec"]["files"]
    assert files[-1]["path"] == "main.jl"
    assert "JULIA RULES" in files[0]["prompt"]
    assert "write only `config.jl`" in files[0]["prompt"]


@needs_julia
def test_stage_10_writes_the_project_itself_if_the_draft_stays_wrong(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrong = {**_DRAFT, "main.jl": _DRAFT["main.jl"].replace("dp += k", "dp += 2k")}
    config = _orchestrator(tmp_path / "o", files=wrong, cost=0)
    monkeypatch.setattr(julia_review, "MAX_REPAIRS", 1)
    llm = stage_10._LLM("no idea", stage_10._reply(stage_10.PROJECT), _APPROVED)
    stage_dir, result = _stage_10(tmp_path, monkeypatch, llm, config)
    assert result.status is StageStatus.DONE, result.error
    assert "known result was not reproduced" in llm.prompts[0]
    assert {p.name for p in (stage_dir / "experiment").iterdir()} == stage_10.PROJECT.keys()
    assert "first version by berb" in (stage_dir / "experiment_spec.md").read_text("utf-8")
