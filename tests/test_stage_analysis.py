"""Stage 14: which identical conditions are a broken ablation."""

from __future__ import annotations

from berb.pipeline.stage_impls._analysis import _identical_by_design


def test_methods_equal_only_when_switched_off() -> None:
    m = {
        "CP_smoothing0.0_noise0.1": {"ece": 0.2},
        "ULS_smoothing0.0_noise0.1": {"ece": 0.2},
        "CP_smoothing0.1_noise0.1": {"ece": 0.3},
        "ULS_smoothing0.1_noise0.1": {"ece": 0.5},
    }
    assert _identical_by_design("CP_smoothing0.0_noise0.1", "ULS_smoothing0.0_noise0.1", m)


def test_methods_equal_at_every_strength_are_a_failure() -> None:
    m = {f"{c}_smoothing{s}": {"ece": s} for c in ("CP", "ULS") for s in ("0.0", "0.1")}
    assert not _identical_by_design("CP_smoothing0.0", "ULS_smoothing0.0", m)
    assert not _identical_by_design("CP_smoothing0.1", "ULS_smoothing0.1", m)


def test_baseline_that_exists_only_at_zero() -> None:
    m = {"SCE_smoothing0.0": {"e": 1}, "CP_smoothing0.0": {"e": 1}, "CP_smoothing0.1": {"e": 2}}
    assert _identical_by_design("CP_smoothing0.0", "SCE_smoothing0.0", m)
    m["CP_smoothing0.1"] = {"e": 1}  # the parameter does nothing
    assert not _identical_by_design("CP_smoothing0.0", "SCE_smoothing0.0", m)


def test_unrelated_zero_parameter_does_not_excuse_a_failure() -> None:
    # Noise changes the results, but the two methods agree at every noise level.
    m = {f"{c}_noise{n}": {"ece": n} for c in ("CP", "ULS") for n in ("0.0", "0.1")}
    assert not _identical_by_design("CP_noise0.0", "ULS_noise0.0", m)
