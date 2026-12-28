"""Abstract percentage claims must follow from the paper's own tables."""

from __future__ import annotations

import pytest

from berb.integrity.headline import unsupported_headline_changes

TABLE = """
| Method | eps | Blobs ECE | Moons ECE | Accuracy |
|--------|-----|-----------|-----------|----------|
| SCE (Baseline) | 0.0 | 0.2044 ± 0.1458 | 0.0337 ± 0.0042 | 0.9533 |
| ULS | 0.3 | 0.6400 ± 0.2773 | 0.2013 ± 0.0061 | 0.9600 |
| CP | 0.1 | 0.2063 ± 0.1403 | **0.0329 ± 0.0046** | 0.9533 |
"""


def _paper(claim: str, table: str = TABLE) -> str:
    return f"# Title\n\n## Abstract\n{claim}\n\n## Results\nECE fell by 77.7%.\n{table}"


@pytest.mark.parametrize(
    "claim",
    [
        "Smoothing reduced ECE by 2.4% over the baseline.",
        "ECE variance increasing by up to 90% under noise.",
        "Accuracy improved by 0.7%.",
        "We observe a 2.4% reduction in ECE.",
        "It keeps 97% accuracy.",  # not a change claim
        "ECE fell; on average methods improved by an average of 41.3%.",  # not recomputed
    ],
)
def test_supported_or_unchecked(claim: str) -> None:
    assert unsupported_headline_changes(_paper(claim)) == []


def test_contradicted_claim_is_reported() -> None:
    claim = "Smoothing (eps=0.1) reduced Expected Calibration Error (ECE) by 36.7%."
    assert unsupported_headline_changes(_paper(claim)) == [
        "reduced Expected Calibration Error (ECE) by 36.7%"
    ]


def test_direction_matters() -> None:
    # 0.2044 -> 0.6400 is an increase of 213.1%, never a reduction.
    assert unsupported_headline_changes(_paper("ECE increased by 213.1%.")) == []
    assert unsupported_headline_changes(_paper("ECE was reduced by 213.1%.")) != []


def test_nothing_to_check_against() -> None:
    assert unsupported_headline_changes(_paper("Reduced ECE by 36.7%.", table="")) == []
    assert unsupported_headline_changes("No headings. " + TABLE) == []
