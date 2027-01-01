"""Tests for paper_verifier — post-generation fabrication detection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from berb.pipeline.paper_verifier import (
    experiment_code_numbers,
    verify_paper,
)
from berb.pipeline.verified_registry import VerifiedRegistry, prints_as
from berb.templates.conference import NEURIPS_2025
from berb.templates.converter import markdown_to_latex

ARTIFACTS = Path(__file__).resolve().parent.parent / "artifacts"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_registry(**kwargs) -> VerifiedRegistry:
    summary = {
        "best_run": {"metrics": {}},
        "condition_summaries": {},
        "metrics_summary": {},
    }
    conditions = kwargs.get("conditions", {})
    for cond_name, seeds in conditions.items():
        for seed_idx, value in seeds.items():
            summary["best_run"]["metrics"][f"{cond_name}/{seed_idx}/metric"] = value
        mean_val = sum(seeds.values()) / len(seeds)
        summary["condition_summaries"][cond_name] = {"metrics": {"metric": mean_val}}
    pm = kwargs.get("primary_metric")
    if pm is not None:
        summary["best_run"]["metrics"]["primary_metric"] = pm
    return VerifiedRegistry.from_experiment(summary)


# ---------------------------------------------------------------------------
# Unit tests — clean paper
# ---------------------------------------------------------------------------


class TestCleanPaper:
    def test_all_numbers_verified_passes(self):
        reg = _make_registry(
            conditions={"Baseline": {0: 80.0, 1: 82.0}, "Proposed": {0: 90.0, 1: 92.0}},
            primary_metric=91.0,
        )
        tex = r"""
\section{Results}
Our proposed method achieves 91.0000 on the primary metric,
compared to 81.0000 for the baseline.
\begin{table}[htbp]
\centering
\begin{tabular}{lcc}
\toprule
Method & Metric & $n$ \\
\midrule
Baseline & 81.0000 $\pm$ 1.4142 & 2 \\
Proposed & 91.0000 $\pm$ 1.4142 & 2 \\
\bottomrule
\end{tabular}
\end{table}
"""
        result = verify_paper(tex, reg)
        assert result.severity == "PASS"
        assert result.strict_violations == 0

    def test_common_constants_allowed(self):
        reg = _make_registry(conditions={"A": {0: 80.0}})
        tex = r"""
\section{Experimental Setup}
We use a batch size of 64 and train for 100 epochs
with a learning rate of 0.001.
"""
        result = verify_paper(tex, reg)
        assert result.severity == "PASS"

    def test_year_numbers_allowed(self):
        reg = _make_registry(conditions={"A": {0: 80.0}})
        tex = r"""
\section{Introduction}
Following the work of Smith et al. (2025), we propose...
"""
        result = verify_paper(tex, reg)
        assert result.severity == "PASS"


# ---------------------------------------------------------------------------
# Unit tests — fabricated numbers
# ---------------------------------------------------------------------------


class TestFabricatedNumbers:
    def test_fabricated_in_results_rejects(self):
        reg = _make_registry(
            conditions={"Baseline": {0: 80.0}, "Proposed": {0: 90.0}},
        )
        tex = r"""
\section{Results}
Our method achieves 95.5 accuracy.
"""
        result = verify_paper(tex, reg)
        assert result.severity == "REJECT"
        assert result.strict_violations >= 1
        assert any(abs(u.value - 95.5) < 0.01 for u in result.unverified_numbers)

    def test_fabricated_in_table_rejects(self):
        reg = _make_registry(conditions={"A": {0: 80.0}})
        tex = r"""
\section{Results}
\begin{table}[h]
\begin{tabular}{lc}
A & 85.3 \\
\end{tabular}
\end{table}
"""
        result = verify_paper(tex, reg)
        assert result.severity == "REJECT"

    def test_fabricated_in_discussion_warns(self):
        reg = _make_registry(conditions={"A": {0: 80.0}})
        tex = r"""
\section{Discussion}
Compared to prior work reporting 95.5 accuracy, our result is lower.
"""
        result = verify_paper(tex, reg)
        # In Discussion → warning, not reject
        assert result.severity == "WARN"
        assert result.lenient_violations >= 1

    def test_numbers_in_cite_skipped(self):
        reg = _make_registry(conditions={"A": {0: 80.0}})
        tex = r"""
\section{Results}
As shown by \cite{smith2025deep}, our method works.
"""
        result = verify_paper(tex, reg)
        assert result.severity == "PASS"

    def test_numbers_in_comments_skipped(self):
        reg = _make_registry(conditions={"A": {0: 80.0}})
        tex = r"""
\section{Results}
% This is a comment with fake number 99.99
Our method achieves 80.0.
"""
        result = verify_paper(tex, reg)
        assert result.severity == "PASS"


# ---------------------------------------------------------------------------
# Unit tests — fabricated conditions
# ---------------------------------------------------------------------------


class TestUnsupportedMeasurements:
    """What stage 22 refuses to export: invented results in running text."""

    REG = _make_registry(conditions={"Smooth": {0: 0.2828}, "Adaptive": {0: 0.0884}})

    def _flagged(self, text: str, section: str = "Findings") -> list[float]:
        tex = f"\\section{{{section}}}\n{text}\n"
        return [u.value for u in verify_paper(tex, self.REG).unsupported_measurements]

    @pytest.mark.parametrize(
        "text",
        [
            "The error is 0.283 and falls to 0.088.",
            "The error is 0.282.",  # truncated, not rounded
            r"This is a 68.7\% reduction, or about 68\%.",  # derived from the two
            r"We report 95\% confidence intervals over 1000 samples.",
            r"Guo reports 0.417 on this task \cite{guo2017}.",
            "See Section 4.17 and PyTorch 2.17.",
        ],
    )
    def test_supported_or_not_a_result(self, text: str) -> None:
        assert self._flagged(text) == []

    def test_invented_results_are_flagged_in_any_section(self) -> None:
        text = r"Accuracy is 0.936, up 41\% \cite{x}. Then 0.417 and 41\%."
        assert self._flagged(text) == [0.417, 41.0]
        assert self._flagged("Accuracy is 0.936.", "Discussion") == [0.936]
        assert self._flagged("We hold out 0.936 of it.", "Experimental Setup") == []

    def test_close_is_not_a_match(self) -> None:
        # Within 1% of a measured 0.2828, but not that number.
        assert self._flagged("The error is 0.2851.") == [0.2851]

    def test_numbers_in_the_experiment_code_are_known(self) -> None:
        assert experiment_code_numbers({"main.py": "eps = 0.15\nlr=3e-4"}) == {0.15, 3e-4}


class TestSeedStatistics:
    """Statistics that follow from the per-seed values are not fabricated."""

    CONDITIONS = {
        "a": {0: 0.3419, 1: 0.3613, 2: 0.3225},
        "b": {0: 0.2481, 1: 0.2864, 2: 0.2375},
        "c": {0: 0.3242, 1: 0.3537, 2: 0.3190},
    }

    def _bad(self, *rows: str) -> list[float]:
        pytest.importorskip("scipy")
        tex = (
            "\\section{Results}\n\\begin{table}\n\\caption{Scores}\n\\begin{tabular}{lllll}\n"
            "Pair & Diff & 95\\% CI & $p$ & Holm \\\\\n"
            + "\n".join(rows)
            + "\n\\end{tabular}\n\\end{table}\n"
        )
        registry = _make_registry(conditions=self.CONDITIONS)
        return [u.value for u in verify_paper(tex, registry).unverified_numbers]

    def test_paired_statistics_in_either_direction(self) -> None:
        assert not self._bad(
            r"b vs a & $-0.0846$ & [$-0.1081$, $-0.0611$] & 0.004 & 0.008 \\",
            r"a vs c & 0.0096 & [$-0.009$, 0.028] & 0.151 & 0.151 \\",
        )

    def test_scientific_notation_is_matched_at_its_own_precision(self) -> None:
        assert prints_as(0.00031, "3e-4")
        assert not prints_as(0.0042, "3e-4")

    def test_wrong_statistics_are_still_caught(self) -> None:
        bad = self._bad(r"b vs a & $-0.0846$ & [$-0.1382$, $-0.0409$] & 0.004 & 0.033 \\")
        assert bad == [-0.1382, -0.0409, 0.033]


class TestTablePrecision:
    REG = _make_registry(conditions={"a": {0: 0.2828}, "b": {0: 0.0884}})

    def _bad(self, caption: str, header: str, *rows: str) -> list[float]:
        tex = (
            "\\section{Results}\n\\begin{table}\n\\caption{" + caption + "}\n"
            "\\begin{tabular}{lll}\n"
            + "\n".join([header, *rows])
            + "\n\\end{tabular}\n\\end{table}\n"
        )
        found = verify_paper(tex, self.REG).unverified_numbers
        return [u.value for u in found if u.in_table]

    def test_a_close_number_is_not_the_measured_one(self) -> None:
        rows = [r"a & 0.2828 & 0.283 \\", r"b & 0.0884 & 8.84 \\"]
        assert self._bad("Scores", r"M & Error & Rounded \\", *rows) == []
        rows = [r"a & 0.2830 & 0.2851 \\"]
        assert self._bad("Scores", r"M & Error & Other \\", *rows) == [0.2830, 0.2851]

    def test_the_word_configuration_does_not_exempt_results(self) -> None:
        rows = [r"a & 0.4170 & 0.2828 \\", r"b & 0.0884 & 0.0884 \\"]
        header = r"Configuration & Seed 0 & Mean \\"
        assert self._bad("Error per seed", header, *rows) == [0.4170]
        assert self._bad("Error for each configuration", header, *rows) == [0.4170]

    def test_settings_tables_are_exempt(self) -> None:
        rows = [r"Learning rate & 0.0417 \\", r"Decay & 0.0123 \\"]
        assert self._bad("Model configuration", r"Name & Value \\", *rows) == []
        rows = [r"Rate & 0.0417 & 0.0419 \\", r"Decay & 0.0123 & 0.0125 \\"]
        assert self._bad("Hyperparameters per dataset", r"Name & A & B \\", *rows) == []

    def test_scientific_notation_in_text(self) -> None:
        assert not self.REG.matches_as_written("3e-4")


class TestFabricatedConditions:
    def test_unknown_condition_in_table(self):
        reg = _make_registry(conditions={"DQN": {0: 80.0}, "DQN+Abstraction": {0: 90.0}})
        tex = r"""
\section{Results}
\begin{table}[h]
\begin{tabular}{lc}
DQN & 80.0 \\
DQN+Abstraction & 90.0 \\
PPO & 75.0 \\
\end{tabular}
\end{table}
"""
        result = verify_paper(tex, reg)
        assert len(result.fabricated_conditions) >= 1
        assert any(fc.name == "PPO" for fc in result.fabricated_conditions)
        assert result.severity == "REJECT"


# ---------------------------------------------------------------------------
# Unit tests — fabrication rate
# ---------------------------------------------------------------------------


class TestFabricationRate:
    def test_rate_zero_for_clean_paper(self):
        reg = _make_registry(conditions={"A": {0: 80.0}})
        tex = r"""
\section{Results}
Accuracy is 80.0.
"""
        result = verify_paper(tex, reg)
        assert result.fabrication_rate == 0.0

    def test_rate_nonzero_for_fabricated(self):
        reg = _make_registry(conditions={"A": {0: 80.0}})
        tex = r"""
\section{Results}
Accuracy is 99.99 and loss is 45.67.
"""
        result = verify_paper(tex, reg)
        assert result.fabrication_rate > 0.0


# ---------------------------------------------------------------------------
# Integration — real fabricated papers
# ---------------------------------------------------------------------------


class TestRealPapers:
    def _load(self, run_id: str) -> tuple[str, VerifiedRegistry]:
        pattern = f"rc-*-{run_id}"
        matches = sorted(ARTIFACTS.glob(pattern))
        if not matches:
            pytest.skip(f"Artifact {run_id} not found")
        base = matches[0]
        tex_path = base / "stage-22" / "paper.tex"
        summary_path = base / "stage-14" / "experiment_summary.json"
        ref_path = base / "stage-13" / "refinement_log.json"
        if not tex_path.exists() or not summary_path.exists():
            pytest.skip(f"Missing files for {run_id}")
        tex = tex_path.read_text(encoding="utf-8")
        summary = json.loads(summary_path.read_text())
        ref_log = None
        if ref_path.exists():
            ref_log = json.loads(ref_path.read_text())
        reg = VerifiedRegistry.from_experiment(summary, ref_log)
        return tex, reg

    def test_run_e57360_severe_fabrication_detected(self):
        """Run 38 (LACE) — audit found SEVERE fabrication.
        The verifier should REJECT this paper."""
        tex, reg = self._load("e57360")
        result = verify_paper(tex, reg)
        assert result.severity == "REJECT", (
            f"Expected REJECT for severely fabricated paper, got {result.severity}. "
            f"Unverified: {len(result.unverified_numbers)}, "
            f"Fabricated conditions: {[fc.name for fc in result.fabricated_conditions]}"
        )

    def test_run_6a1ec9_severe_fabrication_detected(self):
        """Run 6a1ec9 (FAME) — audit found SEVERE fabrication."""
        tex, reg = self._load("6a1ec9")
        result = verify_paper(tex, reg)
        assert result.severity == "REJECT"

    def test_run_85fefc_fabrication_detected(self):
        """Run 85fefc (CRAFT) — audit found SEVERE fabrication."""
        tex, reg = self._load("85fefc")
        result = verify_paper(tex, reg)
        # Should detect at least some issues
        assert len(result.unverified_numbers) > 0 or len(result.fabricated_conditions) > 0

    def test_run_acbdfa_moderate_fabrication(self):
        """Run acbdfa (CTS) — audit found MODERATE fabrication."""
        tex, reg = self._load("acbdfa")
        result = verify_paper(tex, reg)
        # May or may not reject (moderate case), but should find issues
        assert len(result.unverified_numbers) > 0 or result.lenient_violations > 0


# (text, measured values, whether a run supports it). Table cleaning in stage 22 must
# agree with this check, so tests/test_stage_export.py uses the same cases.
NUMBER_NOTATIONS = [
    ("0.8123\u20130.8456", [0.8123, 0.8456], True),
    ("0.8123-0.8456", [0.8123, 0.8456], True),
    ("\u22120.3517", [-0.3517], True),
    ("1,234.5", [1234.5], True),
    ("1,234", [1234.0], True),
    ("10,000", [0.8123], True),  # a count, not a result
    ("0.8123\u20130.9237", [0.8123], False),
    ("\u22120.4444", [0.8123], False),
    ("-0.5321", [0.8123], False),
    ("9,234.5", [0.8123], False),
]


@pytest.mark.parametrize(("text", "measured", "supported"), NUMBER_NOTATIONS)
def test_number_notations_are_read_as_written(text, measured, supported) -> None:
    registry = _make_registry(conditions={f"C{i}": {0: v} for i, v in enumerate(measured)})
    tex = markdown_to_latex(f"# T\n\n## Results\n\nThe score was {text} overall.\n", NEURIPS_2025)
    assert (verify_paper(tex, registry).unsupported_measurements == []) is supported
