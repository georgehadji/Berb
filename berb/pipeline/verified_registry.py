"""Verified Value Registry — ground truth for all experiment-sourced numbers.

Builds a whitelist of numeric values, condition names, and training config
from ``experiment_summary.json`` and ``refinement_log.json``.  Used by
``paper_verifier.py`` and ``results_table_builder.py`` to ensure that
generated papers contain ONLY numbers grounded in real experiment data.
"""

from __future__ import annotations

import functools
import itertools
import logging
import math
import re
import statistics
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from berb.experiment.supplement import SUPPLEMENTS
from berb.pipeline.contracts import ExperimentSummary

logger = logging.getLogger(__name__)

# Infrastructure metric keys — allowed in paper without verification
_INFRA_KEYS: set[str] = {
    "elapsed_sec",
    "total_elapsed_seconds",
    "TIME_ESTIMATE",
    "SEED_COUNT",
    "time_budget_sec",
    "condition_count",
    "total_runs",
    "total_conditions",
    "total_metric_keys",
    "stopped_early",
}

# Metric key patterns for per-seed results (e.g. "DQN/0/metric")
_NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
_PER_SEED_PATTERN = re.compile(r"^(.+)/(\d+)/(.+)$")


@functools.lru_cache(maxsize=256)
def _last_digit(text: str) -> float:
    """The size of one unit in the last digit of *text*: 0.001 for "0.936", 1e-4 for "3e-4"."""
    return 10.0 ** int(Decimal(text).as_tuple().exponent)


def prints_as(value: float, text: str) -> bool:
    """True when *text* is *value* rounded to the decimals it is written with."""
    return abs(float(text) - value) <= 0.5 * _last_digit(text) + 1e-12


def is_settings_table(
    label: str, rows: list[list[str]], hints: Iterable[str] = ("config", "setting")
) -> bool:
    """True for a table of chosen settings, whose numbers are not results.

    *label* is its caption or header, *rows* are the cells below the header.
    A word from *hints* is not enough on its own:
    "ECE for each configuration" is a results table, with several columns of numbers.
    """
    label = label.lower()
    if re.search(r"hyper-?parameter|(?:training|implementation) detail", label):
        return True
    if not any(hint in label for hint in hints):
        return False
    rows = [r for r in rows if len(r) == len(rows[0])]
    numeric = [
        col for col in zip(*rows, strict=True) if sum(map(_starts_as_number, col)) > len(col) / 2
    ]
    return len(numeric) < 2


def _starts_as_number(cell: str) -> bool:
    return re.match(r"(?:\\[a-z]+\{|[\s$\[({*+-])*\.?\d", cell) is not None


@dataclass
class ConditionResult:
    """Aggregated results for one experimental condition."""

    name: str
    per_seed_values: dict[int, float] = field(default_factory=dict)
    mean: float | None = None
    std: float | None = None
    n_seeds: int = 0
    aggregate_metric: float | None = None  # The condition-level metric

    def compute_stats(self) -> None:
        """Compute mean and std from per-seed values."""
        vals = [v for v in self.per_seed_values.values() if _is_finite(v)]
        self.n_seeds = len(vals)
        if not vals:
            return
        self.mean = sum(vals) / len(vals)
        if len(vals) >= 2:
            variance = sum((v - self.mean) ** 2 for v in vals) / (len(vals) - 1)
            self.std = math.sqrt(variance)
        else:
            self.std = 0.0


@dataclass
class VerifiedRegistry:
    """Registry of all numbers grounded in experiment data."""

    values: dict[float, str] = field(default_factory=dict)
    # The same values, as percentages too, without the rounded copies in ``values``.
    unrounded: set[float] = field(default_factory=set)
    condition_names: set[str] = field(default_factory=set)
    conditions: dict[str, ConditionResult] = field(default_factory=dict)
    primary_metric: float | None = None
    primary_metric_std: float | None = None
    metric_direction: str = "maximize"  # "maximize" or "minimize"
    training_config: dict[str, Any] = field(default_factory=dict)
    paired_tests: list[tuple[float, float]] = field(default_factory=list)  # (difference, p)
    # Intervals, differences and p-values. Kept apart from ``values`` because there are many:
    # they count only when printed exactly, not within the relative tolerance.
    seed_statistics: list[float] = field(default_factory=list)

    def _add_seed_statistics(self) -> None:
        """Register the intervals and paired t-tests that follow from the per-seed values."""
        try:
            from scipy.stats import t as t_dist
        except ImportError:
            return

        def add_interval(vals: list[float]) -> tuple[float, float]:
            mean = statistics.fmean(vals)
            se = statistics.stdev(vals) / math.sqrt(len(vals))
            half = float(t_dist.ppf(0.975, len(vals) - 1)) * se
            self.seed_statistics += [mean, mean - half, mean + half]
            return mean, se

        conds = [
            {s: v for s, v in c.per_seed_values.items() if _is_finite(v)}
            for c in self.conditions.values()
        ]
        for seeds in conds:
            if len(seeds) >= 2:
                add_interval(list(seeds.values()))
        for s1, s2 in itertools.permutations(conds, 2):
            shared = sorted(s1.keys() & s2.keys())
            if len(shared) < 2:
                continue
            mean, se = add_interval([s1[s] - s2[s] for s in shared])
            if se > 0:
                p = 2 * float(t_dist.sf(abs(mean) / se, len(shared) - 1))
                self.paired_tests.append((mean, p))
                self.seed_statistics.append(p)

    def add_value(self, value: float, source: str) -> None:
        """Register a verified numeric value with its provenance."""
        if not _is_finite(value):
            return
        self.values[value] = source
        self.unrounded.add(value)
        # Also register common transformations
        self._add_variants(value, source)

    def _add_variants(self, value: float, source: str) -> None:
        """Register rounding variants and percentage conversions."""
        # Rounded variants (2, 3, 4 decimal places)
        for dp in (1, 2, 3, 4):
            rounded = round(value, dp)
            if rounded != value and rounded not in self.values:
                self.values[rounded] = f"{source} (rounded to {dp}dp)"

        # Percentage conversion: if value is in [0, 1], also register value*100
        if 0.0 < abs(value) <= 1.0:
            pct = value * 100.0
            self.unrounded.add(pct)
            if pct not in self.values:
                self.values[pct] = f"{source} (×100)"
                for dp in (1, 2, 3, 4):
                    pct_r = round(pct, dp)
                    if pct_r not in self.values:
                        self.values[pct_r] = f"{source} (×100, {dp}dp)"

        # If value > 1 and could be a percentage, also register value/100
        if abs(value) > 1.0:
            frac = value / 100.0
            self.unrounded.add(frac)
            if frac not in self.values:
                self.values[frac] = f"{source} (÷100)"

    def is_verified(self, number: float, tolerance: float = 0.01) -> bool:
        """Check if *number* matches any verified value within relative tolerance."""
        if not _is_finite(number):
            return False
        for v in self.values:
            if v == 0.0:
                if abs(number) < 1e-6:
                    return True
            elif abs(number - v) / max(abs(v), 1e-9) <= tolerance:
                return True
        return False

    def matches_as_written(self, text: str) -> bool:
        """Check *text*, such as ``"0.936"``, at the precision it is written with.

        One unit of the last digit is allowed, for truncated values. A relative
        tolerance is too loose for this: with 100 conditions there are thousands
        of registered values, and 1% around each covers nearly every number.
        """
        number = float(text)
        unit = _last_digit(text) + 1e-12
        return any(abs(number - v) <= unit for v in self.values)

    def matches_as_printed(self, text: str, also: Iterable[float] = ()) -> bool:
        """Check that *text* is a known value, or one of *also*, rounded to its own decimals.

        Tables are copied from the data, so they get no slack for truncated values,
        and rounded copies do not count: 0.283 is not a source for "0.2830".
        """
        number = float(text)
        half = 0.5 * _last_digit(text) + 1e-12
        known = itertools.chain(self.unrounded, self.seed_statistics, also)
        return any(abs(number - v) <= half for v in known)

    def lookup(self, number: float, tolerance: float = 0.01) -> str | None:
        """Return the source description if *number* is verified, else None."""
        if not _is_finite(number):
            return None
        for v, src in self.values.items():
            if v == 0.0:
                if abs(number) < 1e-6:
                    return src
            elif abs(number - v) / max(abs(v), 1e-9) <= tolerance:
                return src
        return None

    def verify_condition(self, name: str) -> bool:
        """Check if condition name was actually run."""
        return name in self.condition_names

    @classmethod
    def from_experiment(
        cls,
        experiment_summary: dict,
        refinement_log: dict | None = None,
        *,
        metric_direction: str = "maximize",
    ) -> VerifiedRegistry:
        """Build registry from experiment artifacts.

        Parameters
        ----------
        experiment_summary:
            Parsed ``experiment_summary.json``.
        refinement_log:
            Parsed ``refinement_log.json`` (optional, provides richer per-seed data).
        metric_direction:
            ``"maximize"`` or ``"minimize"`` — used for best-result detection.
        """
        reg = cls(metric_direction=metric_direction)

        # --- 1. Extract condition-level and per-seed metrics ---
        best_run = experiment_summary.get("best_run", {})
        metrics = best_run.get("metrics", {})
        primary = experiment_summary.get("metric_key")
        seeded = [m for m in map(_PER_SEED_PATTERN.match, metrics) if m]
        has_primary = {m[1] for m in seeded if m[3] == primary}

        # Parse per-seed structure: "CondName/seed/metric_key" → value
        for key, value in metrics.items():
            if not isinstance(value, (int, float)) or not _is_finite(value):
                continue
            if key in _INFRA_KEYS:
                reg.training_config[key] = value
                continue

            reg.add_value(value, f"best_run.metrics.{key}")

            m = _PER_SEED_PATTERN.match(key)
            # The primary metric stands for its condition; if unknown, the last one printed
            if m and (m[3] == primary or m[1] not in has_primary):
                cond_name, seed_str, _metric_name = m.group(1), m.group(2), m.group(3)
                seed_idx = int(seed_str)
                if cond_name not in reg.conditions:
                    reg.conditions[cond_name] = ConditionResult(name=cond_name)
                reg.conditions[cond_name].per_seed_values[seed_idx] = value
                reg.condition_names.add(cond_name)

        # --- 2. Extract condition_summaries ---
        for cond_name, cond_data in experiment_summary.get("condition_summaries", {}).items():
            reg.condition_names.add(cond_name)
            if cond_name not in reg.conditions:
                reg.conditions[cond_name] = ConditionResult(name=cond_name)
            cond_metrics = cond_data.get("metrics", {})
            for mk, mv in cond_metrics.items():
                if isinstance(mv, (int, float)) and _is_finite(mv):
                    reg.add_value(mv, f"condition_summaries.{cond_name}.{mk}")
                    reg.conditions[cond_name].aggregate_metric = mv
            for ck, cv in cond_data.items():  # ci95_low, ci95_high, ...
                if _is_finite(cv):
                    reg.add_value(cv, f"condition_summaries.{cond_name}.{ck}")

        # Significance tests stage 14 computed (t_stat, p_value, mean_diff, ...)
        for pair in experiment_summary.get("paired_comparisons") or []:
            for pk, pv in pair.items():
                if _is_finite(pv):
                    reg.add_value(pv, f"paired_comparisons.{pk}")
                    reg.add_value(abs(pv), f"|paired_comparisons.{pk}|")

        # Numbers in the verdicts and notes that the run printed, such as limits
        for statement in experiment_summary.get("statements") or []:
            for number in _NUMBER.findall(statement):
                reg.add_value(float(number), "statements")

        # What the checks fixed in the plan measured, and their limits
        for check in experiment_summary.get("checks") or []:
            for field_name in ("value", "limit"):
                if _is_finite(check.get(field_name)):
                    reg.add_value(check[field_name], f"checks.{check.get('name')}.{field_name}")

        # --- 3. Extract metrics_summary (min/max/mean per key) ---
        for key, stats in experiment_summary.get("metrics_summary", {}).items():
            if key in _INFRA_KEYS:
                continue
            if not isinstance(stats, dict):
                reg.add_value(stats, f"metrics_summary.{key}")
                continue
            for stat_name in ("min", "max", "mean"):
                v = stats.get(stat_name)
                if isinstance(v, (int, float)) and _is_finite(v):
                    reg.add_value(v, f"metrics_summary.{key}.{stat_name}")

        # --- 4. Extract primary_metric ---
        pm = _extract_primary_metric(metrics)
        if pm is not None:
            reg.primary_metric = pm
            reg.add_value(pm, "primary_metric")
        pm_std = metrics.get("primary_metric_std")
        if isinstance(pm_std, (int, float)) and _is_finite(pm_std):
            reg.primary_metric_std = pm_std
            reg.add_value(pm_std, "primary_metric_std")

        # --- 5. Compute per-condition stats ---
        for cond in reg.conditions.values():
            cond.compute_stats()
            if cond.mean is not None:
                reg.add_value(cond.mean, f"{cond.name}.mean")
            if cond.std is not None and cond.std > 0:
                reg.add_value(cond.std, f"{cond.name}.std")

        # --- 6. Compute pairwise differences (for comparative claims) ---
        cond_list = [c for c in reg.conditions.values() if c.mean is not None]
        for i, c1 in enumerate(cond_list):
            for c2 in cond_list[i + 1 :]:
                diff = c1.mean - c2.mean  # type: ignore[operator]
                if _is_finite(diff):
                    reg.add_value(diff, f"diff({c1.name}-{c2.name})")
                    reg.add_value(abs(diff), f"|diff({c1.name},{c2.name})|")
                # Relative improvement
                for a, b in ((c1, c2), (c2, c1)):
                    if b.mean and abs(b.mean) > 1e-9:
                        rel = (a.mean - b.mean) / abs(b.mean) * 100.0  # type: ignore[operator]
                        if _is_finite(rel):
                            reg.add_value(rel, f"rel_improve({a.name} vs {b.name})")
                            reg.add_value(abs(rel), f"|rel_improve({a.name},{b.name})|")

        reg._add_seed_statistics()

        # The paper may also state the spread and differences of the other metrics
        for other in {m[3] for m in seeded if m[1] in has_primary} - {primary}:
            own = {k: v for k, v in metrics.items() if k.endswith(f"/{other}")}
            sub = cls.from_experiment({"metric_key": other, "best_run": {"metrics": own}})
            sub.conditions = {}
            _merge_into(reg, sub)

        # --- 7. Enrich from refinement_log (best iteration only) ---
        if refinement_log:
            _enrich_from_refinement_log(reg, refinement_log)

        logger.info(
            "VerifiedRegistry: %d values, %d conditions (%s), primary_metric=%s",
            len(reg.values),
            len(reg.condition_names),
            ", ".join(sorted(reg.condition_names)),
            reg.primary_metric,
        )
        return reg

    @classmethod
    def from_run_dir(
        cls,
        run_dir: Path,
        *,
        metric_direction: str = "maximize",
        best_only: bool = False,
    ) -> VerifiedRegistry:
        """Build registry from experiment data sources in *run_dir*.

        Parameters
        ----------
        best_only:
            BUG-222: When True, use ONLY ``experiment_summary_best.json``
            (the promoted best iteration) as the ground truth.  This prevents
            regressed REFINE iterations from polluting the verified value set.
            When False (default), merges all ``stage-14*`` data for backward
            compatibility (e.g., pre-built table generation that needs all
            condition names).

        Scans (when ``best_only=False``):
        1. All ``stage-14*/experiment_summary.json`` (sorted, every version)
        2. ``experiment_summary_best.json`` at run root (repair cycle output)
        3. All ``stage-13*/refinement_log.json`` for enrichment
        """
        import json as _json_rd

        target = cls(metric_direction=metric_direction)

        if best_only:
            # BUG-222: Only use promoted best data
            best_path = run_dir / "experiment_summary_best.json"
            if best_path.is_file():
                try:
                    best_data = _json_rd.loads(best_path.read_text(encoding="utf-8"))
                    ExperimentSummary.from_dict(best_data)
                    sub = cls.from_experiment(best_data, metric_direction=metric_direction)
                    _merge_into(target, sub)
                    logger.debug(
                        "from_run_dir(best_only): using experiment_summary_best.json (%d values)",
                        len(sub.values),
                    )
                except (OSError, _json_rd.JSONDecodeError, ValueError) as exc:
                    logger.warning(
                        "from_run_dir(best_only): skipping malformed experiment_summary_best.json: %s",
                        exc,
                    )
            if not target.values:
                # Fallback: no best.json or it was empty — use stage-14/ (non-versioned)
                s14_path = run_dir / "stage-14" / "experiment_summary.json"
                if s14_path.is_file():
                    try:
                        es_data = _json_rd.loads(s14_path.read_text(encoding="utf-8"))
                        ExperimentSummary.from_dict(es_data)
                        sub = cls.from_experiment(es_data, metric_direction=metric_direction)
                        _merge_into(target, sub)
                    except (OSError, _json_rd.JSONDecodeError, ValueError) as exc:
                        logger.warning(
                            "from_run_dir(best_only): skipping malformed %s: %s",
                            s14_path,
                            exc,
                        )
        else:
            # --- 1. All stage-14* experiment summaries ---
            for es_path in sorted(run_dir.glob("stage-14*/experiment_summary.json")):
                try:
                    es_data = _json_rd.loads(es_path.read_text(encoding="utf-8"))
                    ExperimentSummary.from_dict(es_data)
                    sub = cls.from_experiment(es_data, metric_direction=metric_direction)
                    _merge_into(target, sub)
                    logger.debug(
                        "from_run_dir: merged %s (%d values)",
                        es_path.name,
                        len(sub.values),
                    )
                except (OSError, _json_rd.JSONDecodeError, ValueError) as exc:
                    logger.warning("from_run_dir: skipping malformed %s: %s", es_path, exc)

            # --- 2. experiment_summary_best.json (repair cycle output) ---
            best_path = run_dir / "experiment_summary_best.json"
            if best_path.is_file():
                try:
                    best_data = _json_rd.loads(best_path.read_text(encoding="utf-8"))
                    ExperimentSummary.from_dict(best_data)
                    sub = cls.from_experiment(best_data, metric_direction=metric_direction)
                    _merge_into(target, sub)
                    logger.debug(
                        "from_run_dir: merged experiment_summary_best.json (%d values)",
                        len(sub.values),
                    )
                except (OSError, _json_rd.JSONDecodeError, ValueError) as exc:
                    logger.warning(
                        "from_run_dir: skipping malformed experiment_summary_best.json: %s",
                        exc,
                    )

            # --- 3. All refinement logs (enrichment) ---
            for rl_path in sorted(run_dir.glob("stage-13*/refinement_log.json")):
                try:
                    rl_data = _json_rd.loads(rl_path.read_text(encoding="utf-8"))
                    if isinstance(rl_data, dict):
                        _enrich_from_refinement_log(target, rl_data)
                        logger.debug("from_run_dir: enriched from %s", rl_path.name)
                except (OSError, _json_rd.JSONDecodeError) as exc:
                    logger.warning("from_run_dir: skipping malformed %s: %s", rl_path, exc)

        # Small runs that stage 19 added: their numbers may be stated, and nothing else changes,
        # so they cannot move the primary metric or a condition of the main experiment.
        for path in sorted(run_dir.glob(f"stage-19*/{SUPPLEMENTS}")):
            try:
                added = _json_rd.loads(path.read_text(encoding="utf-8"))
                for result in added:
                    sub = cls.from_experiment(result, metric_direction=metric_direction)
                    target.values = {**sub.values, **target.values}
                    target.unrounded |= sub.unrounded
            except (OSError, _json_rd.JSONDecodeError, AttributeError, TypeError) as exc:
                logger.warning("from_run_dir: skipping malformed %s: %s", path, exc)

        # Recompute per-condition stats after merging
        for cond in target.conditions.values():
            cond.compute_stats()
            if cond.mean is not None:
                target.add_value(cond.mean, f"{cond.name}.mean")
            if cond.std is not None and cond.std > 0:
                target.add_value(cond.std, f"{cond.name}.std")

        logger.info(
            "VerifiedRegistry.from_run_dir(%s): %d values, %d conditions (%s)",
            "best_only" if best_only else "all",
            len(target.values),
            len(target.condition_names),
            (", ".join(sorted(target.condition_names)) if target.condition_names else "none"),
        )
        return target

    @classmethod
    def from_files(
        cls,
        experiment_summary_path: Path,
        refinement_log_path: Path | None = None,
        *,
        metric_direction: str = "maximize",
    ) -> VerifiedRegistry:
        """Convenience: build registry from file paths."""
        import json

        exp_data = json.loads(experiment_summary_path.read_text(encoding="utf-8"))
        ref_data = None
        if refinement_log_path and refinement_log_path.exists():
            ref_data = json.loads(refinement_log_path.read_text(encoding="utf-8"))
        return cls.from_experiment(exp_data, ref_data, metric_direction=metric_direction)


def _merge_into(target: VerifiedRegistry, source: VerifiedRegistry) -> None:
    """Merge *source* values, conditions, and condition_names into *target*."""
    target.paired_tests += source.paired_tests
    target.seed_statistics += source.seed_statistics
    for v, desc in source.values.items():
        if v not in target.values:
            target.values[v] = desc
    target.unrounded |= source.unrounded
    target.condition_names |= source.condition_names
    for cname, cresult in source.conditions.items():
        if cname not in target.conditions:
            target.conditions[cname] = ConditionResult(name=cname)
        existing = target.conditions[cname]
        # Merge per-seed values (source wins on conflict — later data is better)
        existing.per_seed_values.update(cresult.per_seed_values)
        if cresult.aggregate_metric is not None:
            existing.aggregate_metric = cresult.aggregate_metric
    # Keep the best primary metric
    if source.primary_metric is not None:
        if target.primary_metric is None:
            target.primary_metric = source.primary_metric
        elif target.metric_direction == "maximize":
            target.primary_metric = max(target.primary_metric, source.primary_metric)
        else:
            target.primary_metric = min(target.primary_metric, source.primary_metric)
    if source.primary_metric_std is not None:
        # Only update std if the source's primary_metric actually won
        if target.primary_metric == source.primary_metric:
            target.primary_metric_std = source.primary_metric_std
    target.training_config.update(source.training_config)


def _enrich_from_refinement_log(reg: VerifiedRegistry, refinement_log: dict) -> None:
    """Add values from the best refinement iteration."""
    best_metric = refinement_log.get("best_metric")
    if isinstance(best_metric, (int, float)) and _is_finite(best_metric):
        reg.add_value(best_metric, "refinement_log.best_metric")

    best_version = refinement_log.get("best_version", "")
    iterations = refinement_log.get("iterations", [])

    for it in iterations:
        ver = it.get("version_dir", "")
        metric = it.get("metric")
        if isinstance(metric, (int, float)) and _is_finite(metric):
            reg.add_value(metric, f"refinement_log.iteration.{ver}")

        # Extract per-seed values from sandbox stdout if available
        for sandbox_key in ("sandbox", "sandbox_after_fix"):
            sandbox = it.get(sandbox_key, {})
            if not isinstance(sandbox, dict):
                continue
            sb_metrics = sandbox.get("metrics", {})
            if isinstance(sb_metrics, dict):
                for mk, mv in sb_metrics.items():
                    if isinstance(mv, (int, float)) and _is_finite(mv) and mk not in _INFRA_KEYS:
                        reg.add_value(mv, f"refinement.{ver}.{sandbox_key}.{mk}")

                        # Parse per-seed keys here too
                        m = _PER_SEED_PATTERN.match(mk)
                        if m:
                            cond_name = m.group(1)
                            seed_idx = int(m.group(2))
                            reg.condition_names.add(cond_name)
                            if cond_name not in reg.conditions:
                                reg.conditions[cond_name] = ConditionResult(name=cond_name)
                            # Only update per_seed if this is the best version
                            if ver == best_version or best_version in ver:
                                reg.conditions[cond_name].per_seed_values[seed_idx] = mv


def _extract_primary_metric(metrics: dict) -> float | None:
    """Extract primary_metric from metrics dict."""
    pm = metrics.get("primary_metric")
    if isinstance(pm, (int, float)) and _is_finite(pm):
        return float(pm)
    return None


def _is_finite(value: Any) -> bool:
    """Check if value is a finite number (not NaN, not Inf, not bool)."""
    if isinstance(value, bool):
        return False
    if not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)
