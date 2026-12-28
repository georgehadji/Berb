"""Stage 22 helpers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from berb.adapters import AdapterBundle
from berb.config import RCConfig
from berb.pipeline.stage_impls._export import _execute_export_publish, _strip_outer_fence
from berb.pipeline.stages import StageStatus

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
