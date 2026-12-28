"""Accuracy that is broken for some seeds only (test set drawn with another seed)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from berb.pipeline._metric_helpers import _detect_runtime_issues, seeds_with_broken_accuracy


@pytest.mark.parametrize("scale", [1, 100])
def test_seeds_that_swing_from_nothing_to_good(scale: int) -> None:
    metrics = {
        "SCE/0/accuracy": 0.33 * scale,
        "SCE/1/accuracy": 0.0,
        "SCE/2/accuracy": 0.67 * scale,
        "CP/0/accuracy": 0.95 * scale,
        "CP/1/accuracy": 0.96 * scale,
        "accuracy": 0.0,
    }
    assert seeds_with_broken_accuracy(metrics) == ["SCE"]


def test_consistently_poor_condition_is_not_broken() -> None:
    metrics = {"lr10/0/accuracy": 1.0, "lr10/1/accuracy": 1.2, "lr01/0/accuracy": 71.0}
    assert seeds_with_broken_accuracy(metrics) == []


def test_reported_as_runtime_issue() -> None:
    result = SimpleNamespace(
        stdout="", stderr="", returncode=0, metrics={"A/0/accuracy": 0.0, "A/1/accuracy": 1.0}
    )
    assert "train and test labels do not match" in _detect_runtime_issues(result)
