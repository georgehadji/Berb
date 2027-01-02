"""The exported paper must keep its text and match the results: stages 17 to 22."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from berb.adapters import AdapterBundle
from berb.experiment.sandbox import parse_metrics
from berb.pipeline import executor as rc_executor
from berb.pipeline.iterative import _promote_best_stage14
from berb.pipeline.runner import _run_diagnosis_and_repair
from berb.pipeline.stages import StageStatus
from berb.pipeline.verified_registry import VerifiedRegistry
from berb.templates import get_template
from berb.templates.converter import markdown_to_latex
from tests.test_experiment_results_flow import FakeLLM, _config, _refined, _run, _script, _stage


@pytest.fixture()
def run_dir(tmp_path: Path) -> Path:
    path = tmp_path / "run"
    path.mkdir()
    return path


@pytest.fixture(autouse=True)
def _no_pdflatex(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "berb.templates.compiler.compile_latex",
        lambda *_a, **_k: SimpleNamespace(success=False, errors=[]),
    )


def _tex(paper: str) -> str:
    return markdown_to_latex(paper, get_template("neurips_2025"))


def _analysed(run_dir: Path, tmp_path: Path, stdout: str, **experiment: Any) -> Any:
    """A run whose only result is *stdout*, analysed by stage 14."""
    cfg = _config(tmp_path, **experiment)
    _refined(run_dir, stdout)
    _run(run_dir, cfg, 14)
    runs = _stage(run_dir, 12) / "runs"
    runs.mkdir()
    payload = {"status": "completed", "metrics": parse_metrics(stdout), "stdout": stdout}
    (runs / "run-1.json").write_text(json.dumps(payload), encoding="utf-8")
    summary = (run_dir / "stage-14" / "experiment_summary.json").read_text(encoding="utf-8")
    (run_dir / "experiment_summary_best.json").write_text(summary, encoding="utf-8")
    return cfg


def _writer_prompt(run_dir: Path, cfg: Any) -> str:
    """Everything stage 17 tells the model."""
    llm = FakeLLM("# Title\n\n## Results\n\nText.")
    rc_executor._execute_paper_draft(_stage(run_dir, 17), run_dir, cfg, AdapterBundle(), llm=llm)
    return "\n".join(llm.prompts)


def _export(run_dir: Path, cfg: Any, paper: str) -> tuple[Any, str]:
    (_stage(run_dir, 19) / "paper_revised.md").write_text(paper, encoding="utf-8")
    result = rc_executor._execute_export_publish(
        _stage(run_dir, 22), run_dir, cfg, AdapterBundle(), llm=None
    )
    return result, (run_dir / "stage-22" / "paper_final.md").read_text(encoding="utf-8")


# --- Conversion to LaTeX ---


def test_code_blocks_do_not_cut_the_paper() -> None:
    block = "```\nx = 1\n```"
    tex = _tex(
        f"# Title\n\n## Abstract\n\nOur abstract.\n\n## Introduction\n\nOpening words.\n\n{block}\n\n"
        f"## Method\n\n{'Long method text. ' * 60}\n\n{block}\n\n## Conclusion\n\nClosing words.\n"
    )
    assert "Our abstract." in tex
    assert "Opening words." in tex
    assert "Closing words." in tex


def test_a_paper_wrapped_in_a_fence_is_unwrapped() -> None:
    paper = "# Title\n\n## Introduction\n\nOpening words.\n\n```\nx = 1\n```\n\nClosing words."
    tex = _tex(f"Here is the paper:\n\n```markdown\n{paper}\n```\n")
    assert "Here is the paper" not in tex
    assert "\\section{Introduction}" in tex
    assert "Closing words." in tex


def test_tables_with_the_same_header_and_other_numbers_are_kept() -> None:
    table = "| Method | Accuracy |\n|---|---|\n| base | {} |\n| ours | {} |\n"
    tex = _tex(
        "# Title\n\n## Results\n\nOn CIFAR-10:\n\n"
        + table.format(0.71, 0.82)
        + "\nOn CIFAR-100:\n\n"
        + table.format(0.43, 0.54)
        + "\nEnd.\n"
    )
    assert "0.82" in tex
    assert "0.54" in tex


def test_a_repeated_table_is_dropped() -> None:
    table = "| Method | Accuracy |\n|---|---|\n| ours | 0.82 |\n"
    tex = _tex(f"# Title\n\n## Results\n\n{table}\nText.\n\n## Discussion\n\n{table}\nEnd.\n")
    assert tex.count("0.82") == 1


# --- Export ---


def test_removing_a_repeated_disclaimer_leaves_the_rest(tmp_path: Path, run_dir: Path) -> None:
    cfg = _analysed(run_dir, tmp_path, "condition=ours accuracy: 0.93\naccuracy: 0.93")
    _, final = _export(
        run_dir,
        cfg,
        "# Title\n\n## Method\n\nDue to computational constraints, we use one model.\n\n"
        "## Results\n\n| Method | Accuracy |\n|---|---|\n| ours | 0.93 |\n\n"
        "## Limitations\n\nDue to computational constraints, we skip ImageNet. We plan more. "
        "We used 3 seeds instead of 50 due to computational constraints. "
        "The gap is due to computational constraints.\n",
    )
    assert "| ours | 0.93 |" in final
    assert (
        "## Limitations\n\nWe skip ImageNet. We plan more. We used 3 seeds instead of 50." in final
    )
    assert "The gap is due to computational constraints." in final


TWO_METRICS = "\n".join(
    f"condition={cond} seed={seed} accuracy: {acc + seed / 10:.1f}\n"
    f"condition={cond} seed={seed} loss: {loss - seed / 10:.1f}"
    for cond, acc, loss in (("base", 0.5, 0.9), ("ours", 0.7, 0.4))
    for seed in range(3)
)


# --- What stage 17 tells the writer ---


def test_results_table_shows_the_primary_metric(tmp_path: Path, run_dir: Path) -> None:
    cfg = _analysed(run_dir, tmp_path, TWO_METRICS)
    prompt = _writer_prompt(run_dir, cfg)
    assert "ours & \\textbf{0.8000 $\\pm$ 0.1000} & 3" in prompt


def test_spread_of_every_metric_is_a_known_number(tmp_path: Path, run_dir: Path) -> None:
    lines = [
        f"condition=ours seed={seed} accuracy: {acc}\ncondition=ours seed={seed} loss: {loss}"
        for seed, (acc, loss) in enumerate([(0.7, 0.31), (0.8, 0.45), (0.9, 0.52)])
    ]
    _analysed(run_dir, tmp_path, "\n".join(lines))
    registry = VerifiedRegistry.from_run_dir(run_dir, best_only=True)
    assert registry.conditions["ours"].mean == pytest.approx(0.8)
    assert registry.matches_as_printed("0.1000")
    assert registry.matches_as_printed("0.1069")


def test_direction_is_applied_to_the_primary_metric(tmp_path: Path, run_dir: Path) -> None:
    cfg = _analysed(
        run_dir,
        tmp_path,
        "\n".join(
            f"SUMMARY condition={cond} metric={metric} mean={value} std=0.01"
            for metric, values in (("loss", (0.9, 0.4)), ("accuracy", (0.6, 0.8)))
            for cond, value in zip(("baseline", "proposed"), values, strict=True)
        ),
    )
    assert "NEGATIVE RESULT" not in _writer_prompt(run_dir, cfg)


def test_repaired_code_is_described_and_released(
    tmp_path: Path, run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _config(tmp_path)
    _script(run_dir, "accuracy: 0.4")
    _run(run_dir, cfg, 12)
    _run(run_dir, cfg, 13)
    _run(run_dir, cfg, 14)
    fixed = "".join(
        f"print('condition={cond} seed={seed} accuracy: 0.{8 + i}{seed}')\n"
        for i, cond in enumerate(("base", "ours"))
        for seed in range(3)
    )
    llm = FakeLLM(f"```python main.py\n{fixed}```")
    monkeypatch.setattr("berb.llm.create_llm_client", lambda *_a, **_k: llm)
    asyncio.run(_run_diagnosis_and_repair(run_dir, cfg, "t"))
    _promote_best_stage14(run_dir, cfg)

    prompt = _writer_prompt(run_dir, cfg)
    _export(run_dir, cfg, "# Title\n\n## Results\n\nText.\n")

    assert "ours & " in prompt  # the repaired numbers are the ones reported
    assert fixed in prompt
    assert "print('accuracy: 0.4')" not in prompt
    code = (run_dir / "stage-22" / "code" / "main.py").read_text(encoding="utf-8")
    assert code.strip() == fixed.strip()


@pytest.mark.parametrize(
    "stdout",
    [TWO_METRICS, "SUMMARY condition=ours metric=accuracy mean=0.9 std=0.01"],
)
def test_a_multi_seed_run_is_called_multi_seed(tmp_path: Path, run_dir: Path, stdout: str) -> None:
    cfg = _analysed(run_dir, tmp_path, stdout)
    assert "MULTI-SEED" in _writer_prompt(run_dir, cfg)


def test_a_single_seed_run_is_not_called_multi_seed(tmp_path: Path, run_dir: Path) -> None:
    cfg = _analysed(run_dir, tmp_path, "condition=ours seed=0 accuracy: 0.9\naccuracy: 0.9")
    assert "MULTI-SEED" not in _writer_prompt(run_dir, cfg)


# --- Quality gate ---


def _gate(run_dir: Path, cfg: Any, score: int) -> str:
    llm = FakeLLM(json.dumps({"score_1_to_10": score, "verdict": "proceed"}))
    (_stage(run_dir, 19) / "paper_revised.md").write_text("# T\n\nText.\n", encoding="utf-8")
    result = rc_executor._execute_quality_gate(
        _stage(run_dir, 20), run_dir, cfg, AdapterBundle(), llm=llm
    )
    assert result.status is StageStatus.DONE
    return llm.prompts[0]


def test_quality_gate_checks_against_the_reported_results(tmp_path: Path, run_dir: Path) -> None:
    dropped = "\n".join(f"condition=dropped_{i} accuracy: 0.111" for i in range(3))
    cfg = _config(tmp_path)
    _refined(run_dir, dropped)
    _run(run_dir, cfg, 14)
    (run_dir / "stage-14").rename(run_dir / "stage-14_v1")
    (run_dir / "stage-13").rename(run_dir / "stage-13_v1")
    _analysed(run_dir, tmp_path, "condition=ours accuracy: 0.9\ncondition=base accuracy: 0.8")

    prompt = _gate(run_dir, cfg, 9)

    assert "dropped_0" not in prompt
    assert '"ours"' in prompt


def test_a_paper_that_passes_the_gate_is_not_marked_degraded(tmp_path: Path, run_dir: Path) -> None:
    cfg = _analysed(run_dir, tmp_path, "condition=ours accuracy: 0.9\naccuracy: 0.9")
    _gate(run_dir, cfg, 1)
    assert "degraded mode" in _export(run_dir, cfg, "# T\n\nText.\n")[1]

    _gate(run_dir, cfg, 9)

    assert "degraded mode" not in _export(run_dir, cfg, "# T\n\nText.\n")[1]


def test_export_works_once_an_invented_citation_is_removed(
    tmp_path: Path, run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "berb.pipeline.stage_impls._export._resolve_missing_citations", lambda *_: (set(), [])
    )
    monkeypatch.setattr(
        "berb.literature.verify.verify_citations",
        lambda *_a, **_k: SimpleNamespace(hallucinated=0),
    )
    cfg = _analysed(run_dir, tmp_path, "condition=ours accuracy: 0.9\naccuracy: 0.9")
    (_stage(run_dir, 4) / "references.bib").write_text(
        "@article{real2020paper,\n  title = {Real},\n  author = {A Real},\n  year = {2020},\n}\n",
        encoding="utf-8",
    )
    result, _ = _export(run_dir, cfg, "# T\n\nAs in [real2020paper] and [fake2021paper].\n")
    assert result.status is StageStatus.FAILED

    result, _ = _export(run_dir, cfg, "# T\n\nAs in [real2020paper].\n")

    assert result.status is StageStatus.DONE, result.error


def test_a_numerical_study_keeps_its_tables_and_may_state_ratios(
    tmp_path: Path, run_dir: Path
) -> None:
    lines = "\n".join(
        f"condition={name} accuracy: {value}"
        for name, value in (("trough", 11861.5), ("peak", 484.25), ("red", 777.5))
    )
    cfg = _analysed(run_dir, tmp_path, f"{lines}\naccuracy: 777.5")
    topic = "Which modulation spectrum sets transport through cantori of the Chirikov standard map?"
    cfg = replace(cfg, research=replace(cfg.research, topic=topic))
    paper = (
        "# Title\n\n## Abstract\n\nText.\n\n## Results\n\n"
        "The trough band was slower by a factor of 24.49.\n\n"
        "| Spectrum | T |\n|---|---|\n| Trough | 11861.5 |\n| Peak | 484.25 |\n"
    )
    result, _ = _export(run_dir, cfg, paper)
    assert result.status is StageStatus.DONE, result.error

    result, final = _export(run_dir, cfg, paper + "| Red | 912.37 |\n")
    assert result.status is StageStatus.FAILED and "912.37" in result.error
    assert "912.37" in final  # named, not blanked

    result, _ = _export(run_dir, cfg, paper.replace("24.49", "31.77"))
    assert result.status is StageStatus.FAILED and "31.77" in result.error
