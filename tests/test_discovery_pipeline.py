"""The discovery loop inside a pipeline run (stages replaced by fakes)."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest

import berb.pipeline.discovery as disc
import berb.pipeline.runner as runner
from berb.adapters import AdapterBundle
from berb.config import RCConfig
from berb.pipeline._helpers import StageResult
from berb.pipeline.checkpoint import load_checkpoint
from berb.pipeline.stages import Stage, StageStatus


def cfg(tmp_path, **disc_kw):
    d = {
        "project": {"name": "t", "mode": "full-auto"},
        "research": {
            "topic": "topic",
            "discovery": {"enabled": True, "max_cycles": 1, "width": 1, **disc_kw},
        },
        "runtime": {"timezone": "UTC"},
        "notifications": {"channel": "console"},
        "knowledge_base": {"backend": "markdown", "root": str(tmp_path / "kb")},
        "llm": {
            "provider": "openai-compatible",
            "base_url": "http://x",
            "api_key_env": "NOPE",
            "primary_model": "m",
        },
        "experiment": {"metric_direction": "maximize", "repair": {"enabled": False}},
    }
    return RCConfig.from_dict(d, check_paths=False)


calls = []


def fake(decision="proceed", metrics=(), fail=None, block=None):
    def f(stage, *, run_dir, run_id, config, adapters, auto_approve_gates=False):
        calls.append((Path(run_dir), stage, config.research.topic))
        d = Path(run_dir) / f"stage-{int(stage):02d}"
        d.mkdir(parents=True, exist_ok=True)
        if stage == fail:
            return StageResult(stage=stage, status=StageStatus.FAILED, artifacts=(), error="boom")
        dec = "proceed"
        if stage == Stage.RESULT_ANALYSIS:
            (d / "experiment_summary.json").write_text(
                json.dumps({"metrics_summary": {"primary_metric": {"mean": 0.9}}})
            )
        if stage == Stage.RESEARCH_DECISION:
            dec = decision
            (d / "decision_structured.json").write_text(json.dumps({"decision": decision}))
        if stage == block and not auto_approve_gates:
            return StageResult(
                stage=stage, status=StageStatus.BLOCKED_APPROVAL, artifacts=(), decision="block"
            )
        return StageResult(stage=stage, status=StageStatus.DONE, artifacts=(), decision=dec)

    return f


def run(tmp_path, config, **kw):
    calls.clear()
    return asyncio.run(
        runner.execute_pipeline(
            run_dir=tmp_path, run_id="r", config=config, adapters=AdapterBundle(), **kw
        )
    )


def test_fresh_run_has_stages_1_to_6_before_the_discovery_slice(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "execute_stage", fake())
    run(tmp_path, cfg(tmp_path), auto_approve_gates=True)
    assert calls[0][1] == Stage.TOPIC_INIT, (
        f"first stage executed: {calls[0][1].name} in {calls[0][0]}"
    )


def test_slice_is_told_which_task_to_run(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "execute_stage", fake())
    run(tmp_path, cfg(tmp_path), auto_approve_gates=True, from_stage=Stage.SYNTHESIS)
    d, _, topic = next(c for c in calls if "discovery" in str(c[0]))
    task = (d / "task.txt").read_text()
    assert task in topic, f"task={task!r} but stage saw topic={topic!r}"


def test_pivot_inside_slice_stays_in_slice(tmp_path, monkeypatch):
    calls.clear()
    monkeypatch.setattr(runner, "execute_stage", fake(decision="pivot"))
    asyncio.run(
        runner.execute_pipeline(
            run_dir=tmp_path,
            run_id="r",
            config=cfg(tmp_path),
            adapters=AdapterBundle(),
            from_stage=Stage.SYNTHESIS,
            to_stage=Stage.RESEARCH_DECISION,
        )
    )
    past = [c[1].name for c in calls if c[1] > Stage.RESEARCH_DECISION]
    assert not past, f"stages beyond to_stage ran: {past}"


def test_promotes_the_task_with_the_best_metric(tmp_path, monkeypatch):
    vals = {"a": 0.1, "b": 0.9}

    def f(stage, *, run_dir, **kw):
        d = Path(run_dir) / f"stage-{int(stage):02d}"
        d.mkdir(parents=True, exist_ok=True)
        if stage == Stage.RESULT_ANALYSIS:  # the file real stage 14 writes
            (d / "experiment_summary.json").write_text(
                json.dumps(
                    {
                        "metrics_summary": {
                            "primary_metric": {"mean": vals[kw["config"].research.topic[0]]}
                        }
                    }
                )
            )
        if stage == Stage.RESEARCH_DECISION:
            (d / "decision_structured.json").write_text('{"decision": "proceed"}')
        return StageResult(stage=stage, status=StageStatus.DONE, artifacts=())

    monkeypatch.setattr(runner, "execute_stage", f)
    import dataclasses

    for name in ("a", "b"):
        c = cfg(tmp_path)
        c = dataclasses.replace(c, research=dataclasses.replace(c.research, topic=name))
        ex = disc.make_stage_slice_executor(
            run_dir=tmp_path, run_id="r", config=c, adapters=AdapterBundle()
        )
        asyncio.run(ex(name, 1))
    disc.promote_best_task(tmp_path, maximize=True)
    got = json.loads((tmp_path / "stage-14/experiment_summary.json").read_text())[
        "metrics_summary"
    ]["primary_metric"]["mean"]
    assert got == 0.9, (
        f"promoted metric {got}; index={(tmp_path / 'discovery/index.jsonl').read_text()}"
    )


def test_resume_after_crash_keeps_promoted_slice(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "execute_stage", fake(fail=Stage.PAPER_OUTLINE))
    for n in range(1, 7):
        runner.CheckpointManager().write(tmp_path, Stage(n), "r")
    run(tmp_path, cfg(tmp_path), auto_approve_gates=True, from_stage=Stage.SYNTHESIS)
    assert any(c[1] == Stage.PAPER_OUTLINE and c[0] == tmp_path for c in calls)
    nxt = load_checkpoint(tmp_path).next_stage
    assert nxt == Stage.PAPER_OUTLINE, f"resume would restart at {nxt.name}"


def test_gate_not_skipped_with_discovery(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "execute_stage", fake(block=Stage.EXPERIMENT_DESIGN))
    run(
        tmp_path,
        cfg(tmp_path),
        auto_approve_gates=False,
        stop_on_gate=True,
        from_stage=Stage.SYNTHESIS,
    )
    later = sorted({c[1].name for c in calls if c[1] > Stage.EXPERIMENT_DESIGN})
    assert not later, f"ran past the unapproved gate: {later}"


def test_overlapping_slices_are_charged_exactly_what_was_spent(tmp_path, monkeypatch):
    from berb.llm.cost_tracker import get_cost_tracker

    def f(stage, *, run_dir, **kw):
        if stage == Stage.SYNTHESIS:
            get_cost_tracker().record_from_llm_response("m", 1, 1, reported_cost=3.0)
        return StageResult(stage=stage, status=StageStatus.DONE, artifacts=())

    monkeypatch.setattr(runner, "execute_stage", f)
    ex = disc.make_stage_slice_executor(
        run_dir=tmp_path, run_id="r", config=cfg(tmp_path), adapters=AdapterBundle()
    )

    async def both():
        return await asyncio.gather(ex("a", 1), ex("b", 1))

    assert round(sum(o.cost_usd for o in asyncio.run(both())), 6) == 6.0


def test_loop_without_a_winner_falls_back_to_one_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "execute_stage", fake(decision="pivot"))
    run(tmp_path, cfg(tmp_path), auto_approve_gates=True, from_stage=Stage.SYNTHESIS)
    assert any(c[0] == tmp_path and c[1] == Stage.SYNTHESIS for c in calls)
    assert any(c[0] == tmp_path and c[1] == Stage.PAPER_OUTLINE for c in calls)


def test_disabled_loop_runs_each_stage_once(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "execute_stage", fake())
    run(tmp_path, cfg(tmp_path, enabled=False), auto_approve_gates=True)
    assert sorted(c[1] for c in calls) == list(Stage)


def test_loop_is_skipped_when_gates_need_approval(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(runner, "execute_stage", fake(block=Stage.EXPERIMENT_DESIGN))
    with caplog.at_level("WARNING"):
        run(tmp_path, cfg(tmp_path), stop_on_gate=True, from_stage=Stage.SYNTHESIS)
    assert not (tmp_path / "discovery").exists()
    assert calls[-1][:2] == (tmp_path, Stage.EXPERIMENT_DESIGN)
    assert "needs gates to be approved automatically" in caplog.text


def test_stop_during_the_loop_ends_the_run_and_can_be_resumed(tmp_path, monkeypatch):
    stop = threading.Event()
    stages = fake()

    def f(stage, **kw):
        if "discovery" in str(kw["run_dir"]) and stage == Stage.HYPOTHESIS_GEN:
            stop.set()
        return stages(stage, **kw)

    monkeypatch.setattr(runner, "execute_stage", f)
    run(tmp_path, cfg(tmp_path), auto_approve_gates=True, stop_event=stop)
    assert not [c for c in calls if c[0] == tmp_path and c[1] >= Stage.SYNTHESIS]
    assert not (tmp_path / "world_model.json").exists()
    summary = json.loads((tmp_path / "pipeline_summary.json").read_text())
    assert summary["final_status"] == "stopped"


def test_spans_return_to_the_run_after_the_loop(tmp_path, monkeypatch):
    from berb.pipeline import tracing

    monkeypatch.setattr(runner, "execute_stage", fake())
    run(tmp_path, cfg(tmp_path), auto_approve_gates=True)
    assert tracing._output_dir == tmp_path


@pytest.mark.parametrize("direction", ["maximize", "minimize"])
def test_a_task_without_a_metric_never_wins(tmp_path, direction):
    rows = [
        {"task_dir": "none", "admitted": True, "metric_key": "", "effect_size": 0.0},
        {"task_dir": "real", "admitted": True, "metric_key": "loss", "effect_size": 0.4},
    ]
    if direction == "maximize":
        rows[1]["effect_size"] = -0.4
    (tmp_path / "discovery").mkdir()
    (tmp_path / "discovery/index.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    assert disc.promote_best_task(tmp_path, maximize=direction == "maximize") == "real"


def test_metric_of_another_name_is_not_used(tmp_path):
    (tmp_path / "stage-14").mkdir()
    (tmp_path / "stage-14/experiment_summary.json").write_text(
        json.dumps({"metrics_summary": {"runtime": {"mean": 99.0}}})
    )
    assert disc._read_metric(tmp_path, "accuracy") == ("", 0.0)
