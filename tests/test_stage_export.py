"""Stage 22 helpers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from berb.adapters import AdapterBundle
from berb.config import RCConfig
from berb.literature.verify import VerificationReport
from berb.pipeline._figure_helpers import _generate_neurips_checklist
from berb.pipeline.stage_impls._archive import _sanitize_fabricated_data
from berb.pipeline.stage_impls._export import _execute_export_publish, _strip_outer_fence
from berb.pipeline.stages import StageStatus
from tests.test_paper_verifier import NUMBER_NOTATIONS

_PAPER = "# Title\n\n```python\nx = 1\n```\n\nEnd."


@pytest.mark.parametrize("wrapped", [f"```markdown\n{_PAPER}\n```", f"\n```\n{_PAPER}\n```\n"])
def test_outer_fence_is_removed_and_inner_code_kept(wrapped: str) -> None:
    assert _strip_outer_fence(wrapped) == _PAPER


def test_unfenced_paper_is_unchanged() -> None:
    assert _strip_outer_fence(_PAPER) == _PAPER


@pytest.mark.parametrize(
    ("claim", "status"),
    [
        ("The error is 0.283 with smoothing 0.15.", StageStatus.DONE),
        ("The error is 0.283 and accuracy 0.936.", StageStatus.FAILED),
    ],
)
def test_export_is_refused_for_a_number_no_experiment_produced(
    tmp_path: Path, claim: str, status: StageStatus
) -> None:
    run_dir = tmp_path / "run"
    for name, text in {
        "stage-19/paper_revised.md": f"# T\n\n## Introduction\n\n{claim}\n",
        "stage-13/experiment_final/main.py": "eps = 0.15\n",
        "experiment_summary_best.json": json.dumps(
            {
                "metrics_summary": {
                    "m": {"min": 0.2828, "max": 0.2828, "mean": 0.2828, "count": 1}
                },
                "best_run": {"metrics": {"m": 0.2828}},
            }
        ),
    }.items():
        (run_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (run_dir / name).write_text(text, encoding="utf-8")
    stage_dir = run_dir / "stage-22"
    stage_dir.mkdir()
    config = RCConfig.load(
        Path(__file__).parent.parent / "configs/config.arc.example.yaml", check_paths=False
    )

    result = _execute_export_publish(stage_dir, run_dir, config, AdapterBundle(), llm=None)

    assert result.status is status, result.error
    if status is StageStatus.FAILED:
        assert "0.936" in result.error and "0.283" not in result.error
        report = json.loads((stage_dir / "paper_verification.json").read_text(encoding="utf-8"))
        assert [n["value"] for n in report["blocking_numbers"]] == [0.936]


def test_checklist_makes_no_claim_for_the_authors() -> None:
    checklist = _generate_neurips_checklist()
    assert "Yes" not in checklist
    assert checklist.count("[To be completed by the authors]") == 5


def _export_with_ablation_chart(tmp_path: Path, paper: str, bib: str = "") -> list[str]:
    run_dir = tmp_path / "run"
    (run_dir / "stage-14/charts").mkdir(parents=True)
    (run_dir / "stage-14/charts/ablation_analysis.png").write_bytes(b"png")
    (run_dir / "stage-19").mkdir()
    (run_dir / "stage-19/paper_revised.md").write_text(paper, encoding="utf-8")
    if bib:
        (run_dir / "stage-04").mkdir()
        (run_dir / "stage-04/references.bib").write_text(bib, encoding="utf-8")
    stage_dir = run_dir / "stage-22"
    stage_dir.mkdir()
    config = RCConfig.load(
        Path(__file__).parent.parent / "configs/config.arc.example.yaml", check_paths=False
    )

    _execute_export_publish(stage_dir, run_dir, config, AdapterBundle(), llm=None)

    return (stage_dir / "paper_final.md").read_text(encoding="utf-8").splitlines()


def test_added_chart_does_not_renumber_the_papers_own_figures(tmp_path: Path) -> None:
    lines = _export_with_ablation_chart(
        tmp_path,
        "# T\n\n## Method\n\nText.\n\n## Results\n\nSee Figure 1.\n\n"
        "![Scores](charts/scores.png)\n\nText.\n\n## Conclusion\n\nText.\n",
    )
    own = lines.index("![Scores](charts/scores.png)")
    added = lines.index("![Figure 2: Ablation Analysis](charts/ablation_analysis.png)")
    assert own < added < lines.index("## Conclusion")


def test_chart_is_inserted_before_the_heading_not_inside_it(tmp_path: Path) -> None:
    lines = _export_with_ablation_chart(
        tmp_path, "# T\n\n## Method\n\nText.\n\n## Results\n\nText.\n"
    )
    chart = next(i for i, line in enumerate(lines) if "ablation_analysis.png" in line)
    assert lines.index("## Method") < chart < lines.index("## Results")


@pytest.mark.parametrize(
    ("text", "measured", "supported"),
    [
        *NUMBER_NOTATIONS,
        ("95,432", [0.8123], False),
        ("81.2%\u201384.6%", [81.2, 84.6], True),
        ("StepLR-330", [0.8123], True),
        ("seeds 21-25", [0.8123], True),
    ],
)
def test_table_cleaning_agrees_with_the_number_check(
    tmp_path: Path, text: str, measured: list[float], supported: bool
) -> None:
    summary = {
        "metric_key": "acc",
        "best_run": {"metrics": {}},
        "condition_summaries": {f"C{i}": {"metrics": {"acc": v}} for i, v in enumerate(measured)},
        "metrics_summary": {f"C{i}": {"mean": v} for i, v in enumerate(measured)},
    }
    (tmp_path / "experiment_summary_best.json").write_text(json.dumps(summary), encoding="utf-8")
    table = f"| Method | score |\n|---|---|\n| A | {text} |\n"
    assert (text in _sanitize_fabricated_data(table, tmp_path)[0]) is supported


def test_sources_cited_with_a_semicolon_stay_in_the_bibliography(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "berb.literature.verify.verify_citations", lambda *a, **k: VerificationReport()
    )
    keys = ["kim2020alpha", "roe2021beta", "lee2022gamma", "poe2019unused"]
    bib = "\n".join(f"@article{{{k},\n  title={{Paper {k}}},\n  year={{2020}}\n}}" for k in keys)
    _export_with_ablation_chart(
        tmp_path,
        "# T\n\n## Introduction\n\nShown before [kim2020alpha; roe2021beta] and [lee2022gamma].\n",
        bib,
    )
    out = tmp_path / "run/stage-22"
    kept = (out / "references.bib").read_text(encoding="utf-8")
    assert [k for k in keys if k in kept] == keys[:3]
    assert "\\cite{kim2020alpha, roe2021beta}" in (out / "paper.tex").read_text(encoding="utf-8")
