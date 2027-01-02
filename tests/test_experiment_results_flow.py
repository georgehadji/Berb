"""Experiment numbers must reach the summary unchanged: stages 12 to 15 end to end."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from berb.adapters import AdapterBundle
from berb.config import RCConfig
from berb.llm.client import LLMResponse
from berb.pipeline import executor as rc_executor
from berb.pipeline._io_helpers import _run_crashed
from berb.pipeline.iterative import (
    _promote_best_stage14,
    _version_rollback_stages,
    record_decision_history,
)
from berb.pipeline.stages import Stage


class FakeLLM:
    """Answers each call with the next text, repeating the last one."""

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []

    def chat(self, messages: list[dict[str, str]], **_: object) -> LLMResponse:
        self.prompts.append(messages[-1]["content"])
        text = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return LLMResponse(content=text, model="fake-model")


def _config(tmp_path: Path, **experiment: Any) -> RCConfig:
    data = {
        "project": {"name": "t", "mode": "docs-first"},
        "research": {"topic": "t", "domains": ["ml"]},
        "runtime": {"timezone": "UTC"},
        "notifications": {"channel": "local"},
        "knowledge_base": {"backend": "markdown", "root": str(tmp_path / "kb")},
        "llm": {
            "provider": "openai-compatible",
            "base_url": "http://localhost:1/v1",
            "api_key_env": "RC_TEST_KEY",
            "primary_model": "fake-model",
        },
        "experiment": {
            "mode": "sandbox",
            "metric_key": "accuracy",
            "metric_direction": "maximize",
            "sandbox": {"python_path": sys.executable},
            "figure_agent": {"enabled": False},
            **experiment,
        },
    }
    return RCConfig.from_dict(data, project_root=tmp_path, check_paths=False, check_security=False)


@pytest.fixture()
def run_dir(tmp_path: Path) -> Path:
    path = tmp_path / "run"
    path.mkdir()
    return path


def _stage(run_dir: Path, number: int) -> Path:
    path = run_dir / f"stage-{number:02d}"
    path.mkdir(exist_ok=True)
    return path


def _script(run_dir: Path, stdout: str) -> None:
    exp = _stage(run_dir, 10) / "experiment"
    exp.mkdir()
    (exp / "main.py").write_text(f"print({stdout!r})\n", encoding="utf-8")


def _run(run_dir: Path, cfg: RCConfig, number: int, llm: Any = None) -> Path:
    stage_dir = _stage(run_dir, number)
    execute = {
        12: rc_executor._execute_experiment_run,
        13: rc_executor._execute_iterative_refine,
        14: rc_executor._execute_result_analysis,
        15: rc_executor._execute_research_decision,
    }[number]
    execute(stage_dir, run_dir, cfg, AdapterBundle(), llm=llm)
    return stage_dir


def _summary(run_dir: Path, cfg: RCConfig) -> dict[str, Any]:
    stage_dir = _run(run_dir, cfg, 14)
    return json.loads((stage_dir / "experiment_summary.json").read_text(encoding="utf-8"))


def _refined(run_dir: Path, *stdouts: str, best: int = 1) -> None:
    """Write a stage 13 log in which iteration *best* won."""
    from berb.experiment.sandbox import parse_metrics

    iterations = []
    for i, stdout in enumerate(stdouts, 1):
        metrics = parse_metrics(stdout)
        iterations.append(
            {
                "version_dir": f"experiment_v{i}/",
                "metric": metrics.get("accuracy"),
                "sandbox": {"metrics": metrics, "stdout": stdout},
            }
        )
    log = {"best_version": f"experiment_v{best}/", "iterations": iterations}
    (_stage(run_dir, 13) / "refinement_log.json").write_text(json.dumps(log), encoding="utf-8")


def _code(stdout: str) -> str:
    return f"```python\nprint({stdout!r})\n```"


# --- The stage 12 run is a result too ---


def test_first_run_is_reported_when_refinement_never_beats_it(
    tmp_path: Path, run_dir: Path
) -> None:
    cfg = _config(tmp_path, max_iterations=2)
    _script(run_dir, "condition=ours accuracy: 0.9\naccuracy: 0.9")
    _run(run_dir, cfg, 12)
    _run(run_dir, cfg, 13, FakeLLM(_code("condition=ours accuracy: 0.6\naccuracy: 0.6")))
    log = json.loads((run_dir / "stage-13" / "refinement_log.json").read_text(encoding="utf-8"))
    assert log["best_metric"] == 0.9

    summary = _summary(run_dir, cfg)

    assert summary["best_run"]["metrics"]["accuracy"] == 0.9
    assert summary["condition_summaries"]["ours"]["metrics"]["accuracy"] == 0.9


def test_first_run_is_reported_when_refinement_has_no_metrics(
    tmp_path: Path, run_dir: Path
) -> None:
    cfg = _config(tmp_path, max_iterations=1)
    _script(run_dir, "accuracy: 0.9")
    _run(run_dir, cfg, 12)
    _run(run_dir, cfg, 13, FakeLLM(_code("nothing")))

    assert _summary(run_dir, cfg)["metrics_summary"]["accuracy"]["mean"] == 0.9


# --- A repaired iteration is reported with its repaired numbers ---


def test_repaired_iteration_reports_the_numbers_after_the_fix(
    tmp_path: Path, run_dir: Path
) -> None:
    cfg = _config(tmp_path, max_iterations=1)
    _script(run_dir, "nothing")
    _run(run_dir, cfg, 12)
    broken = _code("accuracy: 0.2\nloss is nan")
    fixed = _code("accuracy: 0.8")
    _run(run_dir, cfg, 13, FakeLLM(broken, fixed))
    log = json.loads((run_dir / "stage-13" / "refinement_log.json").read_text(encoding="utf-8"))
    assert (log["best_metric"], log["best_version"]) == (0.8, "experiment_v1/")

    assert _summary(run_dir, cfg)["best_run"]["metrics"]["accuracy"] == 0.8


# --- Per-seed values ---

SEEDS = "\n".join(
    f"condition={cond} seed={seed} accuracy: {value}"
    for cond, values in {"base": (0.5, 0.6, 0.7), "ours": (0.7, 0.9, 0.8)}.items()
    for seed, value in enumerate(values)
)


def test_condition_value_is_the_mean_over_seeds(tmp_path: Path, run_dir: Path) -> None:
    _refined(run_dir, SEEDS + "\nSUMMARY condition=base metric=accuracy mean=0.6 std=0.1")

    conditions = _summary(run_dir, _config(tmp_path))["condition_summaries"]

    assert conditions["base"]["metrics"]["accuracy"] == pytest.approx(0.6)
    assert conditions["ours"]["metrics"]["accuracy"] == pytest.approx(0.8)


def _plan(run_dir: Path, *baselines: Any) -> None:
    plan = json.dumps({"baselines": list(baselines)})
    (_stage(run_dir, 9) / "exp_plan.yaml").write_text(plan, encoding="utf-8")


def _seed_lines(**conditions: list[float]) -> str:
    return "\n".join(
        f"condition={name} seed={seed} accuracy: {value}"
        for name, values in conditions.items()
        for seed, value in enumerate(values)
    )


def test_seed_lines_give_intervals_and_paired_tests(tmp_path: Path, run_dir: Path) -> None:
    _plan(run_dir, "base")
    _refined(run_dir, SEEDS)

    summary = _summary(run_dir, _config(tmp_path))

    assert summary["condition_summaries"]["ours"]["n_seeds"] == 3
    assert "ci95_low" in summary["condition_summaries"]["ours"]
    (pair,) = summary["paired_comparisons"]
    assert (pair["method"], pair["n_seeds"]) == ("ours", 3)
    assert pair["mean_diff"] == pytest.approx(0.2)


def test_the_plan_names_the_baselines(tmp_path: Path, run_dir: Path) -> None:
    """Not the alphabet, which made the proposed method the baseline."""
    _plan(run_dir, {"name": "Weak Rule"}, "paper_we_did_not_run", "strong_rule")
    _refined(
        run_dir,
        _seed_lines(
            a_proposed=[0.80, 0.83, 0.81], strong_rule=[0.7, 0.74, 0.7], weak_rule=[0.5, 0.51, 0.55]
        ),
    )

    pairs = _summary(run_dir, _config(tmp_path))["paired_comparisons"]

    assert [(p["method"], p["baseline"]) for p in pairs] == [
        ("a_proposed", "weak_rule"),
        ("strong_rule", "weak_rule"),
        ("a_proposed", "strong_rule"),
    ]


def test_unknown_baseline_gives_no_test(tmp_path: Path, run_dir: Path) -> None:
    _refined(run_dir, SEEDS)

    assert "paired_comparisons" not in _summary(run_dir, _config(tmp_path))


def test_a_constant_difference_is_not_reported_as_no_difference(
    tmp_path: Path, run_dir: Path
) -> None:
    _plan(run_dir, "base")
    _refined(run_dir, _seed_lines(base=[0.25, 0.25, 0.25], ours=[0.5, 0.5, 0.5]))

    assert "paired_comparisons" not in _summary(run_dir, _config(tmp_path))


def test_printed_statistics_are_recomputed(tmp_path: Path, run_dir: Path) -> None:
    printed = "PAIRED: ours vs base mean_diff=0.4 std_diff=0.01 t_stat=69.3 p_value=0.0002"
    regime = "PAIRED: ours vs base regime=hard mean_diff=0.1 std_diff=0.1 t_stat=1.7 p_value=0.23"
    seeds = _seed_lines(base=[0.5, 0.6, 0.55], ours=[0.56, 0.59, 0.62])
    _refined(run_dir, f"{seeds}\n{printed}\n{regime}")

    ours, untouched = _summary(run_dir, _config(tmp_path))["paired_comparisons"]

    assert ours["mean_diff"] == pytest.approx(0.04)
    assert ours["p_value"] == pytest.approx(0.253, abs=0.001)
    assert (untouched["regime"], untouched["p_value"]) == ("hard", 0.23)


def test_a_condition_that_scored_zero_carries_no_test(tmp_path: Path, run_dir: Path) -> None:
    _plan(run_dir, "base")
    printed = "PAIRED: dead vs base mean_diff=-0.3 std_diff=0.3 t_stat=-9.0 p_value=0.001"
    lines = _seed_lines(base=[0.5, 0.6, 0.55], dead=[0.0, 0.7, 0.0], ours=[0.6, 0.0, 0.7])
    _refined(run_dir, f"{lines}\n{printed}")
    llm = FakeLLM("analysis")

    stage_dir = _run(run_dir, _config(tmp_path), 14, llm)

    summary = json.loads((stage_dir / "experiment_summary.json").read_text(encoding="utf-8"))
    (warning,) = summary["empty_result_warnings"]
    assert "'dead'" in warning and "2 of 3" in warning
    assert [p["method"] for p in summary["paired_comparisons"]] == ["ours"]
    assert warning in llm.prompts[0]


def test_zero_is_a_good_error(tmp_path: Path, run_dir: Path) -> None:
    lines = "\n".join(f"condition={c} seed={s} loss: 0.0" for c in "ab" for s in range(3))
    _refined(run_dir, lines)
    cfg = _config(tmp_path, metric_key="loss", metric_direction="minimize")

    assert "empty_result_warnings" not in _summary(run_dir, cfg)


def test_half_the_conditions_at_zero_fail_the_quality_gate(run_dir: Path) -> None:
    from berb.pipeline.iterative import _check_experiment_quality

    summary = {
        "condition_summaries": {"a": {"metrics": {}}, "b": {"metrics": {}}},
        "empty_result_warnings": ["EMPTY RESULT: Condition 'a' ..."],
    }
    (run_dir / "experiment_summary_best.json").write_text(json.dumps(summary), encoding="utf-8")

    assert _check_experiment_quality(run_dir, 0) == (
        False,
        "1 of 2 conditions scored exactly 0",
    )


def test_too_few_seeds_are_disclosed(tmp_path: Path, run_dir: Path) -> None:
    _refined(run_dir, "condition=a seed=0 accuracy: 0.5\ncondition=b seed=0 accuracy: 0.6")

    assert len(_summary(run_dir, _config(tmp_path))["seed_insufficiency_warnings"]) == 2


def test_every_regime_counts(tmp_path: Path, run_dir: Path) -> None:
    lines = [
        f"condition=ours regime={regime} seed={seed} accuracy: {value + seed / 100}"
        for regime, value in {"easy": 0.9, "hard": 0.3}.items()
        for seed in range(3)
    ]
    _refined(run_dir, "\n".join(lines))

    ours = _summary(run_dir, _config(tmp_path))["condition_summaries"]["ours"]

    assert ours["n_seeds"] == 3
    assert ours["metrics"]["accuracy_mean"] == pytest.approx(0.61)


# --- PAIRED lines ---


def test_paired_line_with_scientific_notation() -> None:
    from berb.experiment.sandbox import extract_paired_comparisons

    (pair,) = extract_paired_comparisons(
        "PAIRED: ours vs base mean_diff=1.5e-03 std_diff=2e-04 t_stat=12.9 p_value=3.2e-05"
    )

    assert (pair["p_value"], pair["mean_diff"], pair["std_diff"]) == (3.2e-05, 1.5e-03, 2e-04)


def test_paired_tests_come_from_the_reported_iteration(tmp_path: Path, run_dir: Path) -> None:
    def stdout(accuracy: float, p: float) -> str:
        return (
            f"accuracy: {accuracy}\n"
            f"PAIRED: ours vs base mean_diff=0.1 std_diff=0.1 t_stat=2.0 p_value={p}"
        )

    _refined(run_dir, stdout(0.9, 0.04), stdout(0.5, 0.7), best=1)

    summary = _summary(run_dir, _config(tmp_path))

    assert summary["best_run"]["metrics"]["accuracy"] == 0.9
    assert [p["p_value"] for p in summary["paired_comparisons"]] == [0.04]


# --- The results.json written by the experiment ---


def test_results_json_of_the_experiment_is_read(tmp_path: Path, run_dir: Path) -> None:
    exp = _stage(run_dir, 10) / "experiment"
    exp.mkdir()
    (exp / "main.py").write_text(
        "import json\n"
        "json.dump({'conditions': {'a': {'n_seeds': 1}}}, open('results.json', 'w'))\n"
        "print('accuracy: 0.5')\n",
        encoding="utf-8",
    )

    stage_dir = _run(run_dir, _config(tmp_path), 12)

    run = json.loads((stage_dir / "runs" / "run-1.json").read_text(encoding="utf-8"))
    assert run["metrics"], run["stderr"]
    assert run["structured_results"] == {"conditions": {"a": {"n_seeds": 1}}}
    assert (stage_dir / "seed_validity.json").exists()


# --- "saturated" only applies to scores between 0 and 1 ---


@pytest.mark.parametrize("metrics", [(61.2, 78.9), (212.0, 340.0), (-812.0, -640.0)])
def test_unbounded_metric_is_not_called_saturated(
    tmp_path: Path, run_dir: Path, metrics: tuple[float, float]
) -> None:
    log = {"iterations": [{"metric": m} for m in metrics]}
    (_stage(run_dir, 13) / "refinement_log.json").write_text(json.dumps(log), encoding="utf-8")
    llm = FakeLLM("## Decision\nPROCEED")

    _run(run_dir, _config(tmp_path), 15, llm)

    assert "DEGENERATE REFINE CYCLE" not in llm.prompts[0]


def test_refinement_does_not_call_percentages_saturated(tmp_path: Path, run_dir: Path) -> None:
    cfg = _config(tmp_path, max_iterations=2)
    _script(run_dir, "accuracy: 61.2")
    _run(run_dir, cfg, 12)
    llm = FakeLLM(_code("accuracy: 78.9"))

    _run(run_dir, cfg, 13, llm)

    assert not any("SATURATION DETECTED" in p for p in llm.prompts)


# --- Results of an abandoned hypothesis ---


def _attempt(run_dir: Path, name: str, accuracy: float) -> None:
    """The outputs of stages 8, 10, 13 and 14 for hypothesis *name*."""
    (_stage(run_dir, 8) / "hypotheses.md").write_text(name, encoding="utf-8")
    exp = _stage(run_dir, 10) / "experiment"
    exp.mkdir(exist_ok=True)
    (exp / "main.py").write_text(f"print('{name}')\n", encoding="utf-8")
    final = _stage(run_dir, 13) / "experiment_final"
    final.mkdir()
    (final / "main.py").write_text(f"print('{name}')\n", encoding="utf-8")
    (run_dir / "stage-13" / "refinement_log.json").write_text(
        json.dumps({"best_metric": accuracy, "best_version": "experiment_final/"}),
        encoding="utf-8",
    )
    (_stage(run_dir, 14) / "experiment_summary.json").write_text(
        json.dumps({"metrics_summary": {"accuracy": {"mean": accuracy}}, "hypothesis": name}),
        encoding="utf-8",
    )


def _rollback(run_dir: Path, decision: str, target: Stage, attempt: int) -> None:
    record_decision_history(run_dir, decision, target, attempt)
    _version_rollback_stages(run_dir, target, attempt)


def test_pivot_does_not_promote_the_old_hypothesis(tmp_path: Path, run_dir: Path) -> None:
    _attempt(run_dir, "old", 0.9)
    _rollback(run_dir, "pivot", Stage.HYPOTHESIS_GEN, 1)
    _attempt(run_dir, "new", 0.7)

    _promote_best_stage14(run_dir, _config(tmp_path))

    best = json.loads((run_dir / "experiment_summary_best.json").read_text(encoding="utf-8"))
    assert best["hypothesis"] == (run_dir / "stage-08" / "hypotheses.md").read_text() == "new"


def test_pivot_refines_the_new_code(tmp_path: Path, run_dir: Path) -> None:
    _attempt(run_dir, "old", 0.9)
    _rollback(run_dir, "pivot", Stage.HYPOTHESIS_GEN, 1)
    exp = _stage(run_dir, 10) / "experiment"
    exp.mkdir()
    (exp / "main.py").write_text("print('new')\n", encoding="utf-8")

    _run(run_dir, _config(tmp_path), 13)

    final = run_dir / "stage-13" / "experiment_final" / "main.py"
    assert final.read_text(encoding="utf-8") == "print('new')\n"


def test_refine_still_promotes_the_best_attempt(tmp_path: Path, run_dir: Path) -> None:
    _attempt(run_dir, "same", 0.9)
    _rollback(run_dir, "refine", Stage.ITERATIVE_REFINE, 1)
    _attempt(run_dir, "same", 0.7)

    _promote_best_stage14(run_dir, _config(tmp_path))

    best = json.loads((run_dir / "experiment_summary_best.json").read_text(encoding="utf-8"))
    assert best["metrics_summary"]["accuracy"]["mean"] == 0.9


# --- Repair summary ---


def test_repair_summary_averages_every_seed_once() -> None:
    from berb.experiment.sandbox import parse_metrics
    from berb.pipeline.experiment_repair import _build_experiment_summary_from_run

    run = {"metrics": parse_metrics(SEEDS), "returncode": 0}

    base = _build_experiment_summary_from_run(run, {})["condition_summaries"]["base"]

    assert base["metrics"]["accuracy"] == pytest.approx(0.6)
    assert base["n_seeds"] == 3


# --- Edge cases of the behaviour above ---


@pytest.mark.parametrize(
    "content",
    [
        b'{"conditions": {"a": {"seeds_run": [0, 1]}, "b": {"n_seeds": null}, "c": {}}}',
        b'{"note": "\xe9"}',
        b"[1, 2]",
        b"not json",
    ],
)
def test_odd_results_json_does_not_stop_stage_12(
    tmp_path: Path, run_dir: Path, content: bytes
) -> None:
    exp = _stage(run_dir, 10) / "experiment"
    exp.mkdir()
    (exp / "main.py").write_text(
        f"open('results.json', 'wb').write({content!r})\nprint('accuracy: 0.5')\n",
        encoding="utf-8",
    )

    stage_dir = _run(run_dir, _config(tmp_path), 12)

    run = json.loads((stage_dir / "runs" / "run-1.json").read_text(encoding="utf-8"))
    assert run["metrics"] == {"accuracy": 0.5}
    assert not (stage_dir / "seed_validity.json").exists()


def _stage12_run(run_dir: Path, number: int, **payload: Any) -> None:
    runs = _stage(run_dir, 12) / "runs"
    runs.mkdir(exist_ok=True)
    (runs / f"run-{number}.json").write_text(json.dumps(payload), encoding="utf-8")


def test_best_of_several_first_runs_is_reported(tmp_path: Path, run_dir: Path) -> None:
    _stage12_run(run_dir, 1, metrics={"accuracy": float("nan"), "loss": 1.0})
    _stage12_run(run_dir, 2, metrics={"accuracy": 0.8})
    _stage12_run(run_dir, 3, metrics={"accuracy": "n/a"})
    _stage12_run(run_dir, 4, metrics={"accuracy": 0.7})
    _stage12_run(run_dir, 5, metrics=None)

    assert _summary(run_dir, _config(tmp_path))["best_run"]["metrics"] == {"accuracy": 0.8}


def test_lowest_first_run_is_reported_when_minimizing(tmp_path: Path, run_dir: Path) -> None:
    cfg = _config(tmp_path, metric_key="loss", metric_direction="minimize")
    for number, loss in enumerate((0.4, 0.2, 0.3), 1):
        _stage12_run(run_dir, number, metrics={"loss": loss})

    assert _summary(run_dir, cfg)["best_run"]["metrics"] == {"loss": 0.2}


def test_simulated_numbers_are_not_results(tmp_path: Path, run_dir: Path) -> None:
    cfg = _config(tmp_path, mode="simulated")
    _run(run_dir, cfg, 12)
    assert list((run_dir / "stage-12" / "runs").glob("run-*.json"))

    assert not _summary(run_dir, cfg)["metrics_summary"]


def test_refined_version_that_won_stage_13_is_reported(tmp_path: Path, run_dir: Path) -> None:
    _stage12_run(run_dir, 1, metrics={"balanced_accuracy": 0.9})
    _refined(run_dir, "accuracy: 0.6")

    assert _summary(run_dir, _config(tmp_path))["best_run"]["metrics"] == {"accuracy": 0.6}


def test_unreadable_decision_history_keeps_every_attempt(tmp_path: Path, run_dir: Path) -> None:
    _attempt(run_dir, "same", 0.9)
    _rollback(run_dir, "refine", Stage.ITERATIVE_REFINE, 1)
    _attempt(run_dir, "same", 0.7)
    (run_dir / "decision_history.json").write_text("{", encoding="utf-8")

    _promote_best_stage14(run_dir, _config(tmp_path))

    best = json.loads((run_dir / "experiment_summary_best.json").read_text(encoding="utf-8"))
    assert best["metrics_summary"]["accuracy"]["mean"] == 0.9


def test_refine_after_a_pivot_keeps_only_the_new_hypothesis(tmp_path: Path, run_dir: Path) -> None:
    _attempt(run_dir, "old", 0.9)
    _rollback(run_dir, "pivot", Stage.HYPOTHESIS_GEN, 1)
    _attempt(run_dir, "new", 0.8)
    _rollback(run_dir, "refine", Stage.ITERATIVE_REFINE, 2)
    _attempt(run_dir, "new", 0.6)

    _promote_best_stage14(run_dir, _config(tmp_path))

    best = json.loads((run_dir / "experiment_summary_best.json").read_text(encoding="utf-8"))
    assert (best["hypothesis"], best["metrics_summary"]["accuracy"]["mean"]) == ("new", 0.8)


def test_perfect_scores_are_still_called_saturated(tmp_path: Path, run_dir: Path) -> None:
    log = {"iterations": [{"metric": 1.0}, {"metric": 0.9995}]}
    (_stage(run_dir, 13) / "refinement_log.json").write_text(json.dumps(log), encoding="utf-8")
    llm = FakeLLM("## Decision\nPROCEED")

    _run(run_dir, _config(tmp_path), 15, llm)

    assert "DEGENERATE REFINE CYCLE" in llm.prompts[0]


def test_repair_summary_without_seed_lines_keeps_the_value() -> None:
    from berb.pipeline.experiment_repair import _build_experiment_summary_from_run

    run = {"metrics": {"a/accuracy": 0.5, "a/0/loss": 1.0, "b/accuracy": 0.7}, "returncode": 0}

    conditions = _build_experiment_summary_from_run(run, {})["condition_summaries"]

    assert conditions["a"] == {"metrics": {"accuracy": 0.5, "loss": 1.0}, "n_seeds": 1}
    assert conditions["b"] == {"metrics": {"accuracy": 0.7}, "n_seeds": 1}


# --- Stage 13 scores the rewrite, and only if it ran to the end ---

_OLD_MAIN = "import sys\n\ndef main():\n    print('accuracy: 0.5')\n\nif __name__ == '__main__':\n    main()\n"


def _refine(
    run_dir: Path, cfg: RCConfig, rewrite: str, old_main: str = _OLD_MAIN
) -> dict[str, Any]:
    exp = _stage(run_dir, 10) / "experiment"
    exp.mkdir()
    (exp / "main.py").write_text(old_main, encoding="utf-8")
    _run(run_dir, cfg, 12)
    stage_dir = _run(run_dir, cfg, 13, FakeLLM(f"```filename:main.py\n{rewrite}\n```"))
    return json.loads((stage_dir / "refinement_log.json").read_text(encoding="utf-8"))


def test_a_crashed_rewrite_is_neither_promoted_nor_reported(tmp_path: Path, run_dir: Path) -> None:
    cfg = _config(tmp_path, max_iterations=1)
    log = _refine(run_dir, cfg, "print('accuracy: 0.99', flush=True)\nraise ValueError('late')")

    assert log["iterations"][0]["sandbox"]["metrics"]["accuracy"] == 0.99
    assert (log["best_metric"], log["best_version"]) == (0.5, "experiment/")
    assert _summary(run_dir, cfg)["best_run"]["metrics"]["accuracy"] == 0.5
    assert "0.99" not in rc_executor._collect_raw_experiment_metrics(run_dir)[0]


def test_partial_data_of_a_timeout_still_counts() -> None:
    assert not _run_crashed({"returncode": -1, "timed_out": True})
    assert _run_crashed({"returncode": -1, "timed_out": False})


@pytest.mark.parametrize(
    "rewrite",
    [
        "def main():\n    print('accuracy: 0.9')\n\nmain()",
        "def main():\n    print('accuracy: 0.9')\n\nresult = main()",
        # main() is never called, so the old guard is still needed
        "def main():\n    print('accuracy: 0.9')",
        "def set_seed():\n    pass\n\ndef main():\n    print('accuracy: 0.9')\n\nset_seed()",
        "acc = 0.9\nprint(f'accuracy: {acc}')",
    ],
)
def test_the_old_main_does_not_override_the_rewrite(
    tmp_path: Path, run_dir: Path, rewrite: str
) -> None:
    log = _refine(run_dir, _config(tmp_path, max_iterations=1), rewrite)
    assert log["iterations"][0]["metric"] == 0.9


@pytest.mark.parametrize("old_main", [_OLD_MAIN, _OLD_MAIN.removeprefix("import sys\n\n")])
def test_a_rewrite_without_an_entry_point_gets_the_old_one(
    tmp_path: Path, run_dir: Path, old_main: str
) -> None:
    cfg = _config(tmp_path, max_iterations=1)
    log = _refine(run_dir, cfg, "def helper():\n    return 1", old_main)
    assert log["iterations"][0]["metric"] == 0.5


def test_a_crashed_first_run_is_not_the_bar(tmp_path: Path, run_dir: Path) -> None:
    cfg = _config(tmp_path, max_iterations=1)
    crash = (
        "import json\njson.dump({'accuracy': 0.99}, open('results.json', 'w'))\n"
        "print('accuracy: 0.99', flush=True)\nraise ValueError('late')"
    )
    log = _refine(run_dir, cfg, "print('accuracy: 0.6')", crash)

    runs = run_dir / "stage-12" / "runs"
    run = json.loads((runs / "run-1.json").read_text(encoding="utf-8"))
    assert (run["status"], run["metrics"]) == ("failed", {})
    assert "accuracy: 0.99" in run["stdout"]  # kept for the repair prompt
    assert "structured_results" not in run and not (runs / "results.json").exists()
    assert (log["baseline_metric"], log["best_metric"]) == (None, 0.6)
    assert _summary(run_dir, cfg)["best_run"]["metrics"]["accuracy"] == 0.6
    assert "0.99" not in rc_executor._collect_raw_experiment_metrics(run_dir)[0]


def test_the_remote_runner_keeps_no_metrics_of_a_crash(tmp_path: Path) -> None:
    from berb.experiment.runner import ExperimentRunner

    runner = ExperimentRunner(_config(tmp_path).experiment, tmp_path / "work")
    crash = runner.run_experiment("print('accuracy: 0.99')\nraise ValueError('late')", run_id="r")
    clean = runner.run_experiment("print('accuracy: 0.6')", run_id="r", iteration=1)

    assert (crash.metrics, crash.kept) == ({}, False)
    assert runner.history.best_result is clean


def test_every_result_reaches_the_paper_once(run_dir: Path) -> None:
    from berb.experiment.sandbox import parse_metrics

    lines = [f"condition=case{i} seed=pooled time: {i}.5" for i in range(300)]
    runs = run_dir / "stage-12" / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    payload = {
        "status": "completed",
        "metrics": parse_metrics("\n".join(lines)),
        "stdout": "\n".join([*lines, "total: 7"]),
    }
    (runs / "run-1.json").write_text(json.dumps(payload), encoding="utf-8")

    block, real = rc_executor._collect_raw_experiment_metrics(run_dir)
    assert real
    assert block.count("case299") == 1
    assert "pooled/time: 299.5" in block
    assert "total: 7" in block


def test_equal_cases_of_a_numerical_study_are_not_broken_ablations(
    tmp_path: Path, run_dir: Path
) -> None:
    cfg = _config(tmp_path)
    _refined(run_dir, "condition=white t: 100.0\ncondition=unmodulated t: 100.5\nt: 100.0")
    assert "ablation_warnings" in _summary(run_dir, cfg)

    topic = "Which modulation spectrum sets transport through cantori of the Chirikov standard map?"
    cfg = replace(cfg, research=replace(cfg.research, topic=topic))
    assert "ablation_warnings" not in _summary(run_dir, cfg)


def test_what_a_run_states_reaches_every_later_reader(tmp_path: Path, run_dir: Path) -> None:
    from berb.pipeline.stage_impls._review import _build_ensemble_structured_context
    from berb.pipeline.verified_registry import VerifiedRegistry

    cfg = _config(tmp_path)
    verdict = "verdict: H1 undecided; Wilson interval 0.657 to 0.883, limit 0.75"
    note = "note: the second test was designed after the first results: 2"
    _refined(run_dir, f"condition=a accuracy: 0.9\naccuracy: 0.9\n{verdict}\n{note}")
    llm = FakeLLM("## Decision\nPROCEED")
    _run(run_dir, cfg, 14, FakeLLM("Analysis"))
    summary = json.loads((run_dir / "stage-14" / "experiment_summary.json").read_text("utf-8"))
    assert summary["statements"] == [verdict, note]
    assert not any("note" in key for key in summary["best_run"]["metrics"])
    _run(run_dir, cfg, 15, llm)
    assert verdict in llm.prompts[-1] and note in llm.prompts[-1]
    assert VerifiedRegistry.from_run_dir(run_dir).is_verified(0.883)
    assert note in _build_ensemble_structured_context(run_dir)


def test_the_draft_of_a_numerical_study_gets_its_statements_and_few_references(
    tmp_path: Path, run_dir: Path
) -> None:
    topic = "Which modulation spectrum sets transport through cantori of the Chirikov standard map?"
    cfg = _config(tmp_path)
    cfg = replace(cfg, research=replace(cfg.research, topic=topic))
    verdict = "verdict: H1 undecided; Wilson interval 0.657 to 0.883, limit 0.75"
    runs = _stage(run_dir, 12) / "runs"
    runs.mkdir()
    run = {"run_id": "run-1", "metrics": {"white/t": 100.0, "t": 100.0}, "stdout": verdict}
    (runs / "run-1.json").write_text(json.dumps(run), encoding="utf-8")
    assert _summary(run_dir, cfg)["statements"] == [verdict]  # straight from stage 12

    def paper(i: int, title: str) -> dict[str, str]:
        return {"cite_key": f"key{i}", "title": title}

    rows = [paper(i, f"Crowd counting {i}") for i in range(300)]
    rows += [paper(i, f"Which modulation sets this spectrum {i}") for i in range(310, 410)]
    rows += [paper(i, f"Transport through cantori {i}") for i in range(300, 310)]
    lines = "\n".join(json.dumps(row) for row in rows)
    (_stage(run_dir, 4) / "candidates.jsonl").write_text(lines, encoding="utf-8")
    shortlist = json.dumps({"title": "Crowd counting 7"})  # chosen by a model
    (_stage(run_dir, 5) / "shortlist.jsonl").write_text(shortlist, encoding="utf-8")

    llm = FakeLLM("## Title\nText")
    rc_executor._execute_paper_draft(_stage(run_dir, 17), run_dir, cfg, AdapterBundle(), llm=llm)
    parts = [p for p in llm.prompts if "AVAILABLE REFERENCES" in p]
    assert len(parts) == 3
    for prompt in parts:
        assert verdict in prompt
        assert "[key7]" in prompt and "[key305]" in prompt and "[key8]" not in prompt
        assert prompt.count("TITLE:") == 40
        assert "PER-REGIME" not in prompt and "METHOD NAMING" not in prompt


def test_a_heatmap_leaves_missing_values_blank(tmp_path: Path, monkeypatch: Any) -> None:
    plt = pytest.importorskip("matplotlib.pyplot")
    from berb.experiment.visualize import MAX_BARS, plot_metric_heatmap

    drawn: list[str] = []
    text = plt.Axes.text
    monkeypatch.setattr(
        plt.Axes, "text", lambda ax, x, y, s, **kw: drawn.append(s) or text(ax, x, y, s, **kw)
    )
    cases = {"a": {"metrics": {"t": 2.0, "u": 1.0}}, "b": {"metrics": {"t": 4.0}}}
    assert plot_metric_heatmap(cases, tmp_path / "map.png")
    assert drawn == ["0.00", "0.50", "1.00"]
    many = {f"c{i}": cases["a"] for i in range(MAX_BARS + 1)}
    assert plot_metric_heatmap(many, tmp_path / "many.png") is None
