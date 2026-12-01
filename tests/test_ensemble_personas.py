"""Persona selection for AutomatedReviewerEnsemble (PaperOrchestra PR1)."""

from __future__ import annotations

import pytest

from berb.review.ensemble import REVIEWER_PERSONAS, AutomatedReviewerEnsemble, personas_by_id


def test_default_uses_all_personas() -> None:
    assert AutomatedReviewerEnsemble()._personas == REVIEWER_PERSONAS


def test_personas_subset_is_used() -> None:
    subset = personas_by_id(["reviewer_3", "reviewer_1"])
    ens = AutomatedReviewerEnsemble(personas=subset)
    assert [p.id for p in ens._personas] == ["reviewer_3", "reviewer_1"]


def test_personas_by_id_unknown_raises() -> None:
    with pytest.raises(KeyError):
        personas_by_id(["reviewer_1", "nope"])


def test_empty_personas_rejected() -> None:
    with pytest.raises(ValueError):
        AutomatedReviewerEnsemble(personas=[])
