"""Tests for berb.pipeline.hallucination_detector."""

from __future__ import annotations

from pathlib import Path

from berb.pipeline.hallucination_detector import HallucinationDetector


async def test_number_at_the_end_of_a_sentence(tmp_path: Path) -> None:
    """A sentence ending in "was 0.5." used to raise ValueError and drop the whole report."""
    detector = HallucinationDetector(known_bib_keys=set())
    report = await detector.verify_paper(
        tmp_path / "paper.tex",
        paper_text="Accuracy was 0.5. Later, accuracy was 0.9.",
    )
    assert len(report.self_contradictions) == 1
