"""Stages 14-15: Result analysis and research decision."""

from __future__ import annotations

import json
import logging
import math
import re
import statistics
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

from berb.adapters import AdapterBundle
from berb.config import RCConfig
from berb.experiment.checks import evaluate, planned_checks, read_values
from berb.experiment.sandbox import extract_statements, statements_block
from berb.integrity import check_hypothesis_lock
from berb.llm.client import LLMClient
from berb.llm.registry import figure_vision_model, routes_by_stage
from berb.pipeline._domain import is_numerical_study
from berb.pipeline._helpers import (
    StageResult,
    _build_context_preamble,
    _chat_with_prompt,
    _collect_experiment_results,
    _collect_json_context,
    _get_evolution_overlay,
    _multi_perspective_generate,
    _read_prior_artifact,
    _safe_json_loads,
    _synthesize_perspectives,
    _utcnow_iso,
)
from berb.pipeline._io_helpers import _run_crashed
from berb.pipeline.contracts import StageContract
from berb.pipeline.registry import register_stage
from berb.pipeline.stage_impls._objections import Asker
from berb.pipeline.stages import Stage, StageStatus
from berb.prompts import PromptManager
from berb.reasoning.debate import challenge, find_doubt

logger = logging.getLogger(__name__)

# A parameter set to zero inside a condition name: "smoothing0.0", "dropout=0".
_RE_ZERO_PARAM = re.compile(r"([A-Za-z]+)=?0(?:\.0+)?(?![\d.])")

# Metrics on which a working model does not score exactly zero.
_RE_SCORE_METRIC = re.compile(
    r"(?:^|_)(?:accuracy|acc|f1|auroc|auc|exact_match|precision|recall)(?:_score)?$", re.IGNORECASE
)


def _empty_conditions(
    per_seed: dict[tuple[str, str], dict[int, list[float]]],
    summaries: dict[str, dict[str, Any]],
    metric_key: str,
    *,
    maximize: bool,
) -> dict[str, str]:
    """{condition: warning} for those with a score of exactly zero in half their runs or more."""
    found: dict[str, str] = {}
    for cond, summary in summaries.items():
        for metric, value in summary["metrics"].items():
            if not (_RE_SCORE_METRIC.search(metric) or (maximize and metric == metric_key)):
                continue
            seeds = per_seed.get((cond, metric))
            values = [v for vs in seeds.values() for v in vs] if seeds else [value]
            zeros = values.count(0.0)
            if zeros * 2 >= len(values):
                found[cond] = (
                    f"EMPTY RESULT: Condition '{cond}' scored exactly 0 on {metric} in "
                    f"{zeros} of {len(values)} run(s). It probably measured nothing, so no "
                    f"significance test uses it."
                )
                break
    return found


def _experiment_plan(run_dir: Path) -> dict[str, Any]:
    """The plan of stage 9, or an empty one if it cannot be read."""
    try:
        plan = yaml.safe_load(_read_prior_artifact(run_dir, "exp_plan.yaml") or "")
    except yaml.YAMLError:
        logger.warning("exp_plan.yaml is not valid YAML: its baselines and checks are unknown")
        return {}
    return plan if isinstance(plan, dict) else {}


def _planned_baselines(run_dir: Path, conditions: Iterable[str]) -> list[str]:
    """The conditions that the experiment plan lists as baselines, in plan order."""

    def key(name: object) -> str:
        return re.sub(r"[\W_]+", "", str(name)).lower()

    section = _experiment_plan(run_dir).get("baselines")
    if not isinstance(section, (list, dict)):
        return []
    names = [b.get("name") if isinstance(b, dict) else b for b in section]
    by_key = {key(c): c for c in conditions}
    return list(dict.fromkeys(by_key[key(n)] for n in names if key(n) in by_key))


def _paired_test(
    method: str, baseline: str, seed_data: dict[str, dict[int, float]]
) -> dict[str, object] | None:
    """Paired t-test over the seeds both conditions ran; None if it cannot be computed."""
    try:
        from scipy.stats import t as student_t
    except ImportError:
        logger.warning("scipy is not installed: no paired tests computed")
        return None
    a, b = seed_data.get(method, {}), seed_data.get(baseline, {})
    diffs = [a[s] - b[s] for s in sorted(a.keys() & b.keys())]
    if len(diffs) < 3:
        return None
    mean, std = statistics.mean(diffs), statistics.stdev(diffs)
    if std == 0 and mean != 0:
        return None  # no variance to test the difference against
    t = mean / (std / len(diffs) ** 0.5) if std else 0.0
    return {
        "method": method,
        "baseline": baseline,
        "mean_diff": round(mean, 6),
        "std_diff": round(std, 6),
        "t_stat": round(t, 4),
        "p_value": float(f"{2 * student_t.sf(abs(t), len(diffs) - 1):.3g}"),
        "n_seeds": len(diffs),
        "source": "pipeline_computed",
    }


def _verified_comparisons(
    printed: list[dict[str, Any]],
    seed_data: dict[str, dict[int, float]],
    baselines: list[str],
    *,
    excluded: set[str],
) -> list[dict[str, object]]:
    """The tests to report: ours wherever the per-seed results allow one.

    The experiment's own code printed *printed*. A line stays as it is only if it
    cannot be recomputed, for instance because it covers a single regime.
    """
    result: list[dict[str, object]] = []
    done: set[frozenset[str]] = set()
    for pair in printed:
        method, baseline = pair["method"], pair["baseline"]
        if excluded & {method, baseline}:
            continue
        ours = None if pair.get("regime") else _paired_test(method, baseline, seed_data)
        if ours is None:
            result.append(pair)
            continue
        if frozenset((method, baseline)) in done:
            continue
        done.add(frozenset((method, baseline)))
        if any(
            not math.isclose(float(pair[k]), float(str(ours[k])), rel_tol=0.05, abs_tol=1e-3)
            for k in ("mean_diff", "p_value")
        ):
            logger.warning(
                "The experiment printed mean_diff=%s p=%s for %s vs %s; its per-seed results "
                "give mean_diff=%s p=%s, which are used instead",
                pair["mean_diff"],
                pair["p_value"],
                method,
                baseline,
                ours["mean_diff"],
                ours["p_value"],
            )
        result.append(ours)
    for baseline in baselines:
        for method in sorted(seed_data):
            names = frozenset((method, baseline))
            if len(names) < 2 or names in done:
                continue
            done.add(names)
            if (ours := _paired_test(method, baseline, seed_data)) is not None:
                result.append(ours)
    return result


def _identical_by_design(cond1: str, cond2: str, metrics: dict[str, Any]) -> bool:
    """True if two methods match only because a shared parameter switches both off.

    At smoothing 0.0 every smoothing method is plain cross-entropy. The proof
    that the code is wired is that results differ once the parameter is not zero.
    """

    def nonzero(cond: str, m: re.Match[str]) -> dict[str, Any]:
        """Results of *cond* at each non-zero value of the parameter."""
        sibling = re.compile(
            re.escape(cond[: m.end(1)]) + r"=?(\d+(?:\.\d+)?)" + re.escape(cond[m.end() :])
        )
        found = ((sibling.fullmatch(c), v) for c, v in metrics.items())
        return {s.group(1): v for s, v in found if s and float(s.group(1)) != 0}

    zeros2 = {m.group(0): m for m in _RE_ZERO_PARAM.finditer(cond2)}
    for m1 in _RE_ZERO_PARAM.finditer(cond1):
        if (m2 := zeros2.get(m1.group(0))) is None:
            continue
        on1, on2 = nonzero(cond1, m1), nonzero(cond2, m2)
        if on1 and on2:
            if any(on1[v] != on2[v] for v in on1.keys() & on2.keys()):
                return True
        # A baseline exists only at zero: the other method must react to the parameter.
        elif any(v != metrics[cond1] for v in (on1 or on2).values()):
            return True
    return False


@register_stage(
    stage=Stage.RESULT_ANALYSIS,
    # PC-10: reads ITERATIVE_REFINE's selection_bias.json, so it must not
    # share a DAG level with stage 13.
    depends_on=frozenset({Stage.EXPERIMENT_RUN, Stage.ITERATIVE_REFINE}),
    contract=StageContract(
        stage=Stage.RESULT_ANALYSIS,
        input_files=("runs/", "selection_bias.json"),
        output_files=("analysis.md", "experiment_summary.json"),
        dod="Metrics analyzed with statistical tests and conclusions",
        error_code="E14_ANALYSIS_ERR",
    ),
)
def _execute_result_analysis(
    stage_dir: Path,
    run_dir: Path,
    config: RCConfig,
    adapters: AdapterBundle,
    *,
    llm: LLMClient | None = None,
    prompts: PromptManager | None = None,
) -> StageResult:
    # --- Collect experiment data ---
    exp_data = _collect_experiment_results(
        run_dir,
        metric_key=config.experiment.metric_key,
        metric_direction=config.experiment.metric_direction,
    )
    runs_dir = _read_prior_artifact(run_dir, "runs/") or ""
    context = ""
    if runs_dir:
        context = json.dumps(_collect_json_context(run_dir, Stage.RESULT_ANALYSIS.value))

    # --- R13-1: Merge Stage 13 (ITERATIVE_REFINE) results if available ---
    # Stage 13 stores richer per-condition metrics in refinement_log.json
    # that _collect_experiment_results() misses (it only scans runs/ dirs).
    from berb.experiment.sandbox import extract_paired_comparisons as _extract_paired

    _refine_log_text = _read_prior_artifact(run_dir, "refinement_log.json")
    if _refine_log_text:
        try:
            _refine_data = json.loads(_refine_log_text)
            _best_iter = None
            _best_ver = _refine_data.get("best_version", "")

            def _get_best_sandbox(it: dict) -> dict:
                """The run that stage 13 scored: the one after the fix, if there was a fix."""
                sbx_fix = it.get("sandbox_after_fix", {})
                sbx = sbx_fix if sbx_fix.get("metrics") else it.get("sandbox", {})
                return {} if _run_crashed(sbx) else sbx

            for _it in _refine_data.get("iterations", []):
                _sbx = _get_best_sandbox(_it)
                _it_metrics = _sbx.get("metrics", {})
                if _it.get("version_dir", "") == _best_ver and _it_metrics:
                    _best_iter = _it
                    break
            # Stage 13 names a version only if it beat the stage 12 run.
            _stage13_won = _best_iter is not None
            # If no version match, take the first iteration with metrics
            if _best_iter is None:
                for _it in _refine_data.get("iterations", []):
                    _sbx = _get_best_sandbox(_it)
                    if _sbx.get("metrics"):
                        _best_iter = _it
                        break
            if _best_iter is not None:
                _sbx = _get_best_sandbox(_best_iter)
                _refine_metrics = _sbx.get("metrics", {})
                # BUG-165 fix: Prefer Stage 13 refinement data when it is
                # actually better.  The old `or True` unconditionally
                # replaced existing data, causing catastrophic regressions
                # (BUG-205: v1=78.93% destroyed by v3=8.65%).
                _refine_is_better = _stage13_won or not exp_data["metrics_summary"]
                if not _refine_is_better and _refine_metrics:
                    # Compare primary_metric values to decide
                    _mkey = config.experiment.metric_key or "primary_metric"
                    _mdir = config.experiment.metric_direction or "maximize"
                    _existing_pm: float | None = None
                    _refine_pm: float | None = None
                    # BUG-214: Use exact match first, then substring fallback
                    # to avoid "accuracy" matching "balanced_accuracy".
                    _ms_items = list((exp_data.get("metrics_summary") or {}).items())
                    for _k, _v in _ms_items:
                        if _k == _mkey:
                            try:
                                _existing_pm = float(_v["mean"] if isinstance(_v, dict) else _v)
                            except (TypeError, ValueError, KeyError):
                                pass
                            break
                    else:
                        for _k, _v in _ms_items:
                            if _mkey in _k:
                                try:
                                    _existing_pm = float(_v["mean"] if isinstance(_v, dict) else _v)
                                except (TypeError, ValueError, KeyError):
                                    pass
                                break
                    _refine_items = list(_refine_metrics.items())
                    for _k, _v in _refine_items:
                        if _k == _mkey:
                            try:
                                _refine_pm = float(_v)
                            except (TypeError, ValueError):
                                pass
                            break
                    else:
                        for _k, _v in _refine_items:
                            if _mkey in _k:
                                try:
                                    _refine_pm = float(_v)
                                except (TypeError, ValueError):
                                    pass
                                break
                    if _existing_pm is None:
                        _refine_is_better = True  # no existing data
                    elif _refine_pm is not None:
                        if _mdir == "maximize":
                            _refine_is_better = _refine_pm > _existing_pm
                        else:
                            _refine_is_better = _refine_pm < _existing_pm
                    logger.info(
                        "Stage 14: Refine metric comparison: existing=%s, refine=%s, "
                        "direction=%s → refine_is_better=%s",
                        _existing_pm,
                        _refine_pm,
                        _mdir,
                        _refine_is_better,
                    )
                if _refine_metrics and _refine_is_better:
                    # Refinement has richer data — rebuild metrics_summary from it
                    _new_summary: dict[str, dict[str, float | None]] = {}
                    for _mk, _mv in _refine_metrics.items():
                        try:
                            _fv = float(_mv)
                            _new_summary[_mk] = {
                                "min": round(_fv, 6),
                                "max": round(_fv, 6),
                                "mean": round(_fv, 6),
                                "count": 1,
                            }
                        except (ValueError, TypeError):
                            pass
                    if _new_summary:
                        exp_data["metrics_summary"] = _new_summary
                        # Also update best_run with refinement data
                        exp_data["best_run"] = {
                            "run_id": "iterative-refine-best",
                            "task_id": "sandbox-main",
                            "status": "completed",
                            "metrics": dict(_refine_metrics.items()),
                            "elapsed_sec": _sbx.get("elapsed_sec", 0),
                            "stdout": "",  # omit for brevity
                            "stderr": _sbx.get("stderr", ""),
                            "timed_out": _sbx.get("timed_out", False),
                        }
                        # Rebuild latex table
                        _ltx = [
                            r"\begin{table}[h]",
                            r"\centering",
                            r"\caption{Experiment Results (Best Refinement Iteration)}",
                            r"\begin{tabular}{lrrrr}",
                            r"\hline",
                            r"Metric & Min & Max & Mean & N \\",
                            r"\hline",
                        ]
                        for _col in sorted(_new_summary.keys()):
                            _s = _new_summary[_col]
                            _ltx.append(
                                f"{_col} & {_s['min']:.4f} & {_s['max']:.4f} "
                                f"& {_s['mean']:.4f} & {_s['count']} \\\\"
                            )
                        _ltx.extend([r"\hline", r"\end{tabular}", r"\end{table}"])
                        exp_data["latex_table"] = "\n".join(_ltx)
                        # Count unique conditions (keys without 'seed' and not ending in _mean/_std)
                        _conditions = {
                            k for k in _refine_metrics if "seed" not in k and not k.endswith("_std")
                        }
                        exp_data["runs"] = [exp_data["best_run"]]
                        exp_data["paired_comparisons"] = _extract_paired(_sbx.get("stdout") or "")
                        exp_data["statements"] = extract_statements(_sbx.get("stdout") or "")
                        exp_data["check_values"] = read_values(_sbx.get("stdout") or "")
                        # Store condition count for accurate reporting
                        exp_data["best_run"]["condition_count"] = len(_conditions)
                        if not context:
                            context = json.dumps(
                                {"refinement_best_metrics": _refine_metrics},
                                indent=2,
                                default=str,
                            )
                        _bm_val = _refine_data.get("best_metric")
                        logger.info(
                            "R13-1: Merged %d metrics from refinement_log (best_metric=%.4f)",
                            len(_refine_metrics),
                            (float(_bm_val) if isinstance(_bm_val, (int, float)) else 0.0),
                        )
        except (json.JSONDecodeError, OSError, KeyError):
            logger.warning("R13-1: Failed to parse refinement_log.json, using Stage 12 data")

    # --- R19-2: PAIRED comparisons printed by the run whose metrics are reported ---
    _all_paired: list[dict[str, object]] = list(exp_data.get("paired_comparisons") or [])

    # --- R19-3: Build structured condition_summaries from metrics ---
    _condition_summaries: dict[str, dict[str, Any]] = {}
    _ms = exp_data.get("metrics_summary", {})
    _best_metrics = {}
    if exp_data.get("best_run") and isinstance(exp_data["best_run"], dict):
        _best_metrics = exp_data["best_run"].get("metrics", {})

    # Group metrics by condition prefix (e.g., "ppo/primary_metric" → condition "ppo")
    # {(condition, metric): {seed: [one value per regime]}}
    _per_seed: dict[tuple[str, str], dict[int, list[float]]] = {}
    for _mk, _mv in _best_metrics.items():
        parts = _mk.split("/")
        if len(parts) >= 2:
            cond = parts[0]
            metric_name = parts[-1]
            if cond not in _condition_summaries:
                _condition_summaries[cond] = {"metrics": {}}
            try:
                _condition_summaries[cond]["metrics"][metric_name] = float(_mv)
                # condition/[regime/]seed/metric: the seed is the last whole number
                _seed = next((p for p in reversed(parts[1:-1]) if p.isdigit()), None)
                if _seed is not None:
                    _seeds = _per_seed.setdefault((cond, metric_name), {})
                    _seeds.setdefault(int(_seed), []).append(float(_mv))
            except (ValueError, TypeError):
                pass

    # A condition's value is its mean over seeds, not the last seed printed.
    # R33: the primary metric per seed is kept for the CIs and paired tests below.
    _seed_data: dict[str, dict[int, float]] = {}  # {condition: {seed: value}}
    for (cond, metric_name), _seeds in _per_seed.items():
        _means = {s: sum(v) / len(v) for s, v in _seeds.items()}
        _condition_summaries[cond]["metrics"][metric_name] = sum(_means.values()) / len(_means)
        if metric_name == config.experiment.metric_key:
            _seed_data[cond] = _means

    # BUG-09 fix: If no condition summaries were built (metrics don't use
    # condition/metric format), try to extract from metrics_summary or
    # structured_results so FigureAgent has data to work with.
    if not _condition_summaries and _ms:
        # Try to parse condition data from metrics_summary keys
        for _mk, _mv in _ms.items():
            parts = _mk.split("/")
            if len(parts) >= 2:
                cond = parts[0]
                metric_name = parts[-1]
                if cond not in _condition_summaries:
                    _condition_summaries[cond] = {"metrics": {}}
                try:
                    # BUG-182: metrics_summary values are dicts {min,max,mean,count},
                    # not plain floats. Extract the mean value.
                    if isinstance(_mv, dict):
                        _val = float(_mv["mean"]) if "mean" in _mv else None
                    else:
                        _val = float(_mv)
                    if _val is not None:
                        _condition_summaries[cond]["metrics"][metric_name] = _val
                except (ValueError, TypeError, KeyError):
                    pass
    if not _condition_summaries:
        # Last resort: build from structured_results condition keys
        _sr = exp_data.get("structured_results", {})
        if isinstance(_sr, dict):
            for _sk, _sv in _sr.items():
                if isinstance(_sv, dict) and _sk not in ("metadata", "config"):
                    _condition_summaries[_sk] = {"metrics": {}}
                    for _smk, _smv in _sv.items():
                        try:
                            _condition_summaries[_sk]["metrics"][_smk] = float(_smv)
                        except (ValueError, TypeError):
                            pass

    # Enrich condition summaries with seed counts, success rates, and CIs
    for _ck, _cv in _condition_summaries.items():
        # Look for success_rate in metrics
        sr_key = f"{_ck}/success_rate"
        if sr_key in _best_metrics:
            try:
                _cv["success_rate"] = float(_best_metrics[sr_key])
            except (ValueError, TypeError):
                pass
        # Count seed-level entries to estimate n_seeds
        _seed_count = 0
        for _mk in _best_metrics:
            if _mk.startswith(f"{_ck}/") and "seed" in _mk.lower():
                _seed_count += 1
        if _seed_count > 0:
            _cv["n_seed_metrics"] = _seed_count

        # R33: Compute mean ± std and bootstrap 95% CI from per-seed data
        if _ck in _seed_data and len(_seed_data[_ck]) >= 3:
            _vals = list(_seed_data[_ck].values())
            import statistics as _stats_mod

            _mean = _stats_mod.mean(_vals)
            _std = _stats_mod.stdev(_vals)
            _cv["metrics"][f"{config.experiment.metric_key}_mean"] = round(_mean, 6)
            _cv["metrics"][f"{config.experiment.metric_key}_std"] = round(_std, 6)
            _cv["n_seeds"] = len(_vals)
            # Bootstrap 95% CI (use local RNG to avoid corrupting global state)
            import random as _rng_mod

            _rng_local = _rng_mod.Random(42)
            _boot_means = []
            for _ in range(1000):
                _sample = [_rng_local.choice(_vals) for _ in range(len(_vals))]
                _boot_means.append(_stats_mod.mean(_sample))
            _boot_means.sort()
            _ci_low = round(_boot_means[int(0.025 * len(_boot_means))], 6)
            _ci_high = round(_boot_means[int(0.975 * len(_boot_means))], 6)
            # IMP-16: Sanity check — CI must contain the mean
            if _ci_low > _mean or _ci_high < _mean:
                logger.warning(
                    "Bootstrap CI [%.4f, %.4f] does not contain mean %.4f "
                    "for condition %s — replacing CI with mean ± 1.96*SE",
                    _ci_low,
                    _ci_high,
                    _mean,
                    _ck,
                )
                _se = _std / (len(_vals) ** 0.5)
                _ci_low = round(_mean - 1.96 * _se, 6)
                _ci_high = round(_mean + 1.96 * _se, 6)
            _cv["ci95_low"] = _ci_low
            _cv["ci95_high"] = _ci_high

    # Count totals
    _total_conditions = len(_condition_summaries) if _condition_summaries else None
    _total_metrics = len(_best_metrics) if _best_metrics else None

    # --- Conditions that scored exactly zero: a broken run, not a weak method ---
    _empty_results = _empty_conditions(
        _per_seed,
        _condition_summaries,
        config.experiment.metric_key,
        maximize=config.experiment.metric_direction == "maximize",
    )
    for _warn in _empty_results.values():
        logger.warning("%s", _warn)

    # --- R33: Paired tests, recomputed from the per-seed results ---
    _baselines = _planned_baselines(run_dir, _condition_summaries)
    if len(_seed_data) >= 2 and not _baselines:
        logger.warning(
            "No condition matches a baseline of the plan: only printed tests are checked"
        )
    _all_paired = _verified_comparisons(
        _all_paired,
        {c: v for c, v in _seed_data.items() if c not in _empty_results},
        _baselines,
        excluded=set(_empty_results),
    )

    # --- P8: Detect identical conditions (broken ablations) ---
    _ablation_warnings: list[str] = []
    # The cases of a numerical study are different systems, not versions of one
    # method: equal results are findings or coincidences, never a broken ablation.
    _compares_methods = not is_numerical_study(config.research.topic)
    if _compares_methods and len(_condition_summaries or {}) >= 2:
        _cond_names = sorted(_condition_summaries.keys())
        _cond_metrics = {
            _c: _s.get("metrics") if isinstance(_s, dict) else None
            for _c, _s in _condition_summaries.items()
        }
        for _i in range(len(_cond_names)):
            for _j in range(_i + 1, len(_cond_names)):
                _c1, _c2 = _cond_names[_i], _cond_names[_j]
                _s1_raw = _condition_summaries[_c1]
                _s2_raw = _condition_summaries[_c2]
                # BUG-133 fix: compare inner metrics dicts, not top-level keys
                _s1_m = _s1_raw.get("metrics", {}) if isinstance(_s1_raw, dict) else {}
                _s2_m = _s2_raw.get("metrics", {}) if isinstance(_s2_raw, dict) else {}
                if not isinstance(_s1_m, dict):
                    _s1_m = {}
                if not isinstance(_s2_m, dict):
                    _s2_m = {}
                _shared_keys = set(_s1_m.keys()) & set(_s2_m.keys())
                if not _shared_keys:
                    continue
                _all_equal = True
                for _sk in _shared_keys:
                    _v1 = _s1_m[_sk]
                    _v2 = _s2_m[_sk]
                    if _v1 != _v2:
                        _all_equal = False
                        break
                if _all_equal and _identical_by_design(_c1, _c2, _cond_metrics):
                    continue
                if _all_equal and _shared_keys:
                    _warn = (
                        f"ABLATION FAILURE: Conditions '{_c1}' and '{_c2}' produce "
                        f"identical outputs across all {len(_shared_keys)} metrics. "
                        f"The ablation is invalid — the differentiating parameter "
                        f"is likely not used in the code."
                    )
                    _ablation_warnings.append(_warn)
                    logger.warning("P8: %s", _warn)
                elif _shared_keys:
                    # R5-BUG-03: Also flag near-identical conditions (< 1% relative diff)
                    _near_identical = True
                    for _sk in _shared_keys:
                        _v1 = _s1_m[_sk]
                        _v2 = _s2_m[_sk]
                        try:
                            _v1f, _v2f = float(_v1), float(_v2)
                            _denom = max(abs(_v1f), abs(_v2f), 1e-12)
                            if abs(_v1f - _v2f) / _denom > 0.01:
                                _near_identical = False
                                break
                        except (TypeError, ValueError):
                            _near_identical = False
                            break
                    if _near_identical:
                        _warn = (
                            f"ABLATION WARNING: Conditions '{_c1}' and '{_c2}' produce "
                            f"near-identical outputs (<1% relative difference) across "
                            f"all {len(_shared_keys)} metrics. The ablation may be trivial."
                        )
                        _ablation_warnings.append(_warn)
                        logger.warning("P8: %s", _warn)

    # --- Improvement B: Validate seed counts ---
    _seed_insufficiency_warnings: list[str] = []
    for _sc_name, _sc_seeds in _seed_data.items():
        _n_seeds = len(_sc_seeds)
        if 0 < _n_seeds < 3:
            _warn = (
                f"SEED_INSUFFICIENCY: Condition '{_sc_name}' has only "
                f"{_n_seeds} seed(s) (minimum 3 required for statistical validity)"
            )
            _seed_insufficiency_warnings.append(_warn)
            logger.warning("B: %s", _warn)

    # --- Write structured experiment summary ---
    summary_payload = {
        "metrics_summary": exp_data["metrics_summary"],
        "total_runs": len(exp_data["runs"]),
        "best_run": exp_data["best_run"],
        "metric_key": config.experiment.metric_key,
        "latex_table": exp_data["latex_table"],
        "generated": _utcnow_iso(),
    }
    if exp_data.get("statements"):
        summary_payload["statements"] = exp_data["statements"]
    if _checks := planned_checks(_experiment_plan(run_dir)):
        summary_payload["checks"] = [
            r.to_dict() for r in evaluate(_checks, exp_data.get("check_values") or {})
        ]
    if _seed_insufficiency_warnings:
        summary_payload["seed_insufficiency_warnings"] = _seed_insufficiency_warnings
    # R13-1: Detect zero-variance across conditions (all conditions identical primary metric)
    if _condition_summaries and len(_condition_summaries) >= 2:
        _primary_vals = []
        for _cs in _condition_summaries.values():
            if isinstance(_cs, dict):
                # Try 'metrics' dict first (actual structure), then 'primary_metric' fallback
                _metrics = _cs.get("metrics", {})
                if isinstance(_metrics, dict) and _metrics:
                    _pv_candidate = next(iter(_metrics.values()), None)
                    if isinstance(_pv_candidate, dict):
                        _pv_candidate = _pv_candidate.get("mean")
                    if isinstance(_pv_candidate, (int, float)):
                        _primary_vals.append(_pv_candidate)
                        continue
                _pm = _cs.get("primary_metric", {})
                _pv = _pm.get("mean") if isinstance(_pm, dict) else _pm
                if isinstance(_pv, (int, float)):
                    _primary_vals.append(_pv)
        if len(_primary_vals) >= 2 and len(set(_primary_vals)) == 1:
            _zv_warn = (
                f"ZERO VARIANCE: All {len(_primary_vals)} conditions have "
                f"identical primary_metric ({_primary_vals[0]}). "
                f"Experiment condition wiring is likely broken."
            )
            _ablation_warnings.append(_zv_warn)
            logger.warning("R13-1: %s", _zv_warn)

    if _ablation_warnings:
        summary_payload["ablation_warnings"] = _ablation_warnings
    if _empty_results:
        summary_payload["empty_result_warnings"] = list(_empty_results.values())
    if _all_paired:
        summary_payload["paired_comparisons"] = _all_paired
    if _condition_summaries:
        summary_payload["condition_summaries"] = _condition_summaries
        summary_payload["condition_metrics"] = _condition_summaries  # alias for quality gate
        summary_payload["total_conditions"] = _total_conditions
    if _total_metrics:
        summary_payload["total_metric_keys"] = _total_metrics
    (stage_dir / "experiment_summary.json").write_text(
        json.dumps(summary_payload, indent=2, default=str), encoding="utf-8"
    )
    if exp_data["latex_table"]:
        (stage_dir / "results_table.tex").write_text(exp_data["latex_table"], encoding="utf-8")

    # --- Build data-augmented prompt ---
    preamble = _build_context_preamble(config, run_dir, include_goal=True, include_hypotheses=True)
    data_context = ""
    if exp_data["metrics_summary"]:
        lines = ["\n## Quantitative Results"]
        for mk, mv in exp_data["metrics_summary"].items():
            if isinstance(mv, dict):
                lines.append(
                    f"- {mk}: mean={mv.get('mean', '?')}, min={mv.get('min', '?')}, "
                    f"max={mv.get('max', '?')}, n={mv.get('count', '?')}"
                )
        data_context = "\n".join(lines)

    # Append structured results if available
    if exp_data.get("structured_results"):
        structured_text = json.dumps(exp_data["structured_results"], indent=2, default=str)
        # Truncate to avoid blowing up context
        if len(structured_text) > 6000:
            structured_text = structured_text[:6000] + "\n... (truncated)"
        data_context += (
            f"\n\n## Structured Experiment Results (from results.json)\n"
            f"```json\n{structured_text}\n```"
        )

    # P8: Inject ablation warnings into data context
    if _ablation_warnings:
        data_context += "\n\nCRITICAL ABLATION WARNINGS:\n"
        for _aw in _ablation_warnings:
            data_context += f"- {_aw}\n"
        data_context += (
            "\nYou MUST address these in your analysis. Identical conditions "
            "mean the ablation design is broken and the comparison is meaningless.\n"
        )

    if _empty_results:
        data_context += "\n\nCRITICAL: CONDITIONS THAT MEASURED NOTHING:\n"
        data_context += "".join(f"- {_w}\n" for _w in _empty_results.values())
        data_context += "Draw no conclusion from these conditions, not even a negative one.\n"
    if _all_paired:
        data_context += (
            "\n\n## Paired Tests (use these, not the ones the experiment printed)\n"
            f"```json\n{json.dumps(_all_paired, indent=1, default=str)}\n```"
        )

    data_context += statements_block(summary_payload)

    if llm is not None and is_numerical_study(config.research.topic):
        # One reader decides each hypothesis by its own condition; roles that look for what
        # "worked well" or for unfair baselines do not fit a question about a system.
        sp = (prompts or PromptManager()).for_stage(
            "result_analysis",
            preamble=preamble,
            data_context=data_context,
            context=context,
            metric_key=config.experiment.metric_key,
        )
        analysis = llm.chat(
            [{"role": "user", "content": sp.user}], system=sp.system, max_tokens=8192
        ).content
    elif llm is not None:
        _pm = prompts or PromptManager()
        from berb.prompts import DEBATE_ROLES_ANALYSIS  # noqa: PLC0415

        # --- Multi-perspective debate ---
        perspectives_dir = stage_dir / "perspectives"
        variables = {
            "preamble": preamble,
            "data_context": data_context,
            "context": context,
        }
        perspectives = _multi_perspective_generate(
            llm, DEBATE_ROLES_ANALYSIS, variables, perspectives_dir
        )
        # --- Synthesize into unified analysis ---
        analysis = _synthesize_perspectives(llm, perspectives, "analysis_synthesize", _pm)
    else:
        # Template with real data if available
        ms = exp_data["metrics_summary"]
        metrics_block = ""
        if ms:
            for mk, mv in ms.items():
                if isinstance(mv, dict):
                    metrics_block += (
                        f"- **{mk}**: mean={mv.get('mean')}, "
                        f"min={mv.get('min')}, max={mv.get('max')}, n={mv.get('count')}\n"
                    )
        else:
            metrics_block = f"- Primary metric key: `{config.experiment.metric_key}`\n- No quantitative data yet.\n"

        analysis = f"""# Result Analysis

## Metrics Summary
{metrics_block}
## Comparative Findings
- Proposed approach results from {len(exp_data["runs"])} run(s) collected.

## Statistical Checks
- Recommend confidence interval and seed-wise variance reporting.

## Limitations
- Limited runs and synthetic constraints.

## Conclusion
- Proceed to decision stage with moderate confidence.

Generated: {_utcnow_iso()}
"""
    (stage_dir / "analysis.md").write_text(analysis, encoding="utf-8")

    artifacts = ["analysis.md", "experiment_summary.json"]
    if (stage_dir / "results_table.tex").exists():
        artifacts.append("results_table.tex")

    # Hypothesis-lock: advisory check that the analysis actually engages
    # with the Stage 8 hypothesis. Never fails the stage — see
    # berb/integrity/hypothesis_lock.py.
    try:
        _hypothesis_text = _read_prior_artifact(run_dir, "hypotheses.md") or ""
        lock_findings = check_hypothesis_lock(
            _hypothesis_text,
            analysis,
            tuple(exp_data["metrics_summary"].keys()),
        )
        if lock_findings:
            (stage_dir / "hypothesis_lock_findings.json").write_text(
                json.dumps([f.to_dict() for f in lock_findings], indent=2),
                encoding="utf-8",
            )
            artifacts.append("hypothesis_lock_findings.json")
            logger.warning(
                "Stage 14: analysis shares no vocabulary with the stated hypothesis (advisory)"
            )
    except Exception:
        logger.debug("Could not run hypothesis-lock screening", exc_info=True)

    # IMP-6 + FA: Generate charts early (Stage 14) so paper draft can reference them
    # Try FigureAgent first (multi-agent intelligent charts), fall back to visualize.py
    _figure_plan_saved = False
    if config.experiment.figure_agent.enabled and llm is not None:
        try:
            from berb.agents.figure_agent import FigureOrchestrator

            _fa_config = replace(
                config.experiment.figure_agent, vision_model=figure_vision_model(config)
            )
            _fa = FigureOrchestrator(llm, _fa_config, stage_dir=stage_dir)

            # Build conditions list from condition_summaries
            _fa_conditions = list(_condition_summaries.keys()) if _condition_summaries else []

            # BUG-09 fix: pass best_run metrics as fallback data if
            # structured_results is empty, so Planner has some data to chart
            _fa_exp_results = exp_data.get("structured_results", {})
            if not _fa_exp_results and _best_metrics:
                _fa_exp_results = {"best_run_metrics": _best_metrics}

            # Read paper draft for Decision Agent analysis
            _paper_draft = (
                _read_prior_artifact(run_dir, "paper_draft.md")
                or _read_prior_artifact(run_dir, "outline.md")
                or ""
            )

            _fa_plan = _fa.orchestrate(
                {
                    "experiment_results": _fa_exp_results,
                    "condition_summaries": _condition_summaries,
                    "metrics_summary": exp_data.get("metrics_summary", {}),
                    "metric_key": config.experiment.metric_key,
                    "conditions": _fa_conditions,
                    "topic": _read_prior_artifact(run_dir, "topic.md") or config.research.topic,
                    "hypothesis": _read_prior_artifact(run_dir, "hypotheses.md") or "",
                    "paper_draft": _paper_draft,
                    "output_dir": str(stage_dir / "charts"),
                    "numerical_study": is_numerical_study(config.research.topic),
                }
            )

            if _fa_plan.figure_count > 0:
                # Save figure plan for Stage 17 to read
                (stage_dir / "figure_plan.json").write_text(
                    json.dumps(_fa_plan.to_dict(), indent=2, default=str),
                    encoding="utf-8",
                )
                _figure_plan_saved = True
                for _cf_name in _fa_plan.get_chart_files():
                    artifacts.append(f"charts/{_cf_name}")
                logger.info(
                    "Stage 14: FigureAgent generated %d charts (%d passed review, %.1fs)",
                    _fa_plan.figure_count,
                    _fa_plan.passed_count,
                    _fa_plan.elapsed_sec,
                )
            else:
                logger.warning("Stage 14: FigureAgent produced no charts, falling back")
        except Exception as _fa_exc:
            logger.warning(
                "Stage 14: FigureAgent failed (%s), falling back to visualize.py",
                _fa_exc,
            )

    # Fallback: legacy visualize.py chart generation
    if not _figure_plan_saved:
        try:
            from berb.experiment.visualize import (
                generate_all_charts as _gen_charts_early,
            )

            _charts_dir = stage_dir / "charts"
            _early_charts = _gen_charts_early(
                run_dir,
                _charts_dir,
                metric_key=config.experiment.metric_key,
            )
            if _early_charts:
                for _cp in _early_charts:
                    artifacts.append(f"charts/{_cp.name}")
                logger.info(
                    "Stage 14: Generated %d early charts (legacy) for paper embedding",
                    len(_early_charts),
                )
        except Exception as _chart_exc:
            logger.warning("Stage 14: Early chart generation failed: %s", _chart_exc)

    # --- Research Integrity: emit evidence_registry.json (Phase 1) ---
    # Built here (not at stage 20) because VerifiedEvidenceRegistry.from_run_dir
    # only reads experiment_summary.json, which this stage produces. Stage 17
    # (claim manifest) reads evidence_registry.json back — building it at
    # stage 20 left every first-pass numeric claim verdict "unsupported"
    # because the file didn't exist yet when stage 17 ran.
    try:
        from berb.integrity import VerifiedEvidenceRegistry as _VER  # noqa: N814

        _evidence_reg = _VER.from_run_dir(run_dir)
        if _evidence_reg.records:
            _evidence_reg.save(run_dir / "evidence_registry.json")
    except Exception:
        logger.debug("Could not build evidence registry", exc_info=True)

    return StageResult(
        stage=Stage.RESULT_ANALYSIS,
        status=StageStatus.DONE,
        artifacts=tuple(artifacts),
        evidence_refs=tuple(f"stage-14/{a}" for a in artifacts),
    )


def _parse_decision(text: str) -> str:
    """Extract PROCEED/PIVOT/REFINE from decision text.

    Looks for the first standalone keyword on its own line after a
    ``## Decision`` heading.  Falls back to a keyword scan of the first
    few lines after the heading, but only matches the keyword itself
    (not mentions inside explanatory prose like "PIVOT is not warranted").
    Returns lowercase ``"proceed"`` / ``"pivot"`` / ``"refine"``.
    Defaults to ``"proceed"`` if nothing matches.
    """
    import re as _re

    text_upper = text.upper()
    # Look in the first occurrence after "## Decision" heading
    decision_section = ""
    for keyword in ("## DECISION", "## Decision", "## decision"):
        if keyword.upper() in text_upper:
            idx = text_upper.index(keyword.upper())
            decision_section = text[idx : idx + 200]
            break
    search_text = decision_section or text[:500]

    # First try: the first line that is just the keyword (possibly with
    # whitespace / markdown bold / trailing punctuation).
    for line in search_text.splitlines():
        stripped = line.strip().strip("*").strip("#").strip().rstrip(".:!")
        if stripped.upper() in ("PROCEED", "PIVOT", "REFINE"):
            return stripped.lower()

    # Fallback (SI-04): the first keyword, as a whole word, in a clause that
    # does not negate it. Whole words keep "Refinements" from reading as
    # REFINE; the clause check keeps "PIVOT is not warranted" and "no reason
    # to PIVOT" from reading as PIVOT, while "not PROCEED; PIVOT instead"
    # still finds PIVOT in its own clause.
    keyword = _re.compile(r"\b(PROCEED|PIVOT|REFINE)\b", _re.IGNORECASE)
    negation = _re.compile(r"\b(not|no|never|without|unwarranted|unnecessary)\b|n't\b", _re.I)
    for clause in _re.split(r"[;,.!?\n]", search_text):
        match = keyword.search(clause)
        if match and not negation.search(clause):
            return match.group(1).lower()
    return "proceed"


# What stages 16 to 23 cost in the first full run ($3.41), with some room.
_KEEP_FOR_THE_PAPER_USD = 4.0
_ARGUMENT_TOKENS = 8_192


def _challenge_decision(
    decision_md: str,
    stage_dir: Path,
    run_dir: Path,
    analysis: str,
    config: RCConfig,
    llm: LLMClient,
) -> str:
    """*decision_md*, with a new decision on top if a doubtful one did not survive its challenge.

    The exchange is kept in ``decision_challenge.json``. A clear decision costs nothing.
    """
    if not config.research.challenge_decision:
        return decision_md
    if not routes_by_stage(config):
        logger.warning("Stage 15: a challenge needs models.by_stage on OpenRouter")
        return decision_md
    decision = _parse_decision(decision_md)
    hypotheses = _read_prior_artifact(run_dir, "hypotheses.md") or ""
    summary = _safe_json_loads(_read_prior_artifact(run_dir, "experiment_summary.json") or "", {})
    doubt = find_doubt(decision, hypotheses, summary)
    if doubt is None:
        return decision_md
    asker = Asker(llm, config, _KEEP_FOR_THE_PAPER_USD)
    result = challenge(
        decision,
        doubt,
        f"## Hypotheses\n{hypotheses}\n\n## Analysis\n{analysis}{statements_block(summary)}",
        challenger=asker.ask("review_second", _ARGUMENT_TOKENS),
        defender=asker.ask("reasoning", _ARGUMENT_TOKENS),
        judge=asker.ask("review", _ARGUMENT_TOKENS),
    )
    logger.info("Stage 15: %s was challenged: %s", decision, result.outcome)
    (stage_dir / "decision_challenge.json").write_text(
        json.dumps(result.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
    )
    if result.after == decision:
        return decision_md
    earlier = re.sub(r"^(#+ )", r"#\1", decision_md, flags=re.MULTILINE)
    return (
        f"# Research Decision\n\n## Decision\n{result.after.upper()}\n\n"
        f"## Justification\n{result.challenge}\n\n> {' '.join(result.quote.split())}\n\n"
        f"The first decision was {decision.upper()}. It was challenged because "
        f"{doubt.reason}, and a third model decided.\n\n"
        f"## The First Decision, No Longer Valid\n{earlier}\n"
    )


@register_stage(
    stage=Stage.RESEARCH_DECISION,
    depends_on=frozenset({Stage.RESULT_ANALYSIS}),
    contract=StageContract(
        stage=Stage.RESEARCH_DECISION,
        input_files=("analysis.md",),
        output_files=("decision.md",),
        dod="PROCEED/PIVOT decision with evidence-based justification",
        error_code="E15_DECISION_FAIL",
    ),
)
def _execute_research_decision(
    stage_dir: Path,
    run_dir: Path,
    config: RCConfig,
    adapters: AdapterBundle,
    *,
    llm: LLMClient | None = None,
    prompts: PromptManager | None = None,
) -> StageResult:
    analysis = _read_prior_artifact(run_dir, "analysis.md") or ""

    # P6: Detect degenerate REFINE cycles — inject warning if metrics stagnate
    _degenerate_hint = ""
    _refine_log = _read_prior_artifact(run_dir, "refinement_log.json")
    if _refine_log:
        try:
            _rl = json.loads(_refine_log)
            _iters = _rl.get("iterations", [])
            _metrics = [it.get("metric") for it in _iters if isinstance(it, dict)]
            _valid = [m for m in _metrics if m is not None]
            # Only a score from 0 to 1 can saturate; 78.9 or -640 cannot.
            _all_saturated = _valid and all(0 <= m <= 0.001 or 0.999 <= m <= 1 for m in _valid)
            _all_identical = len(set(_valid)) <= 1 and len(_valid) >= 2
            if _all_saturated or _all_identical:
                _degenerate_hint = (
                    "\n\nSYSTEM WARNING — DEGENERATE REFINE CYCLE DETECTED:\n"
                    f"Metrics across {len(_valid)} iterations: {_valid}\n"
                    "All iterations produce identical/saturated results. Further REFINE "
                    "cycles CANNOT fix this — the underlying benchmark design is too "
                    "easy/hard. You SHOULD choose PROCEED with a quality caveat rather "
                    "than REFINE again.\n"
                )
                logger.warning("P6: Degenerate refine cycle detected, injecting PROCEED hint")
        except (json.JSONDecodeError, OSError):
            pass

    # Phase 2: Inject experiment diagnosis into decision prompt
    _diagnosis_hint = ""
    _diag_path = run_dir / "experiment_diagnosis.json"
    if _diag_path.exists():
        try:
            _diag_data = json.loads(_diag_path.read_text(encoding="utf-8"))
            _qa = _diag_data.get("quality_assessment", {})
            _mode = _qa.get("mode", "unknown")
            _sufficient = _qa.get("sufficient", False)
            _deficiency_types = _qa.get("deficiency_types", [])
            if not _sufficient:
                _diagnosis_hint = (
                    "\n\n## EXPERIMENT DIAGNOSIS (from automated analysis)\n"
                    f"Quality mode: {_mode}\n"
                    f"Sufficient for full paper: NO\n"
                    f"Issues found: {', '.join(_deficiency_types)}\n\n"
                    "IMPORTANT: The experiment has significant issues. "
                    "If REFINE is chosen, a structured repair prompt is available "
                    "at repair_prompt.txt with specific fixes for identified issues.\n"
                    "If the same issues persist after 2+ REFINE cycles, choose PROCEED "
                    "with appropriate quality caveats.\n"
                )
                logger.info(
                    "Stage 15: Injected experiment diagnosis — mode=%s, issues=%s",
                    _mode,
                    _deficiency_types,
                )
        except (json.JSONDecodeError, OSError):
            pass

    # Improvement C: Check ablation quality — if >50% trivial, push REFINE
    _ablation_refine_hint = ""
    # BUG-DA8-16: Prefer experiment_summary_best.json (promoted best) over
    # alphabetically-last stage-14* (which could be a stale versioned dir)
    _exp_sum_path = run_dir / "experiment_summary_best.json"
    if not _exp_sum_path.is_file():
        _exp_sum_path = None
        from berb.pipeline._io_helpers import _stage_rank

        for _s14 in sorted(
            run_dir.glob("stage-14*/experiment_summary.json"), key=_stage_rank, reverse=True
        ):
            _exp_sum_path = _s14
            break
    # The controls of a numerical study are meant to leave the result unchanged.
    if _exp_sum_path and _exp_sum_path.is_file() and not is_numerical_study(config.research.topic):
        try:
            from berb.pipeline.stage_impls._paper_writing import (
                _check_ablation_effectiveness,
            )

            _abl_exp = json.loads(_exp_sum_path.read_text(encoding="utf-8"))
            _abl_warnings = _check_ablation_effectiveness(_abl_exp, threshold=0.02)
            # The first line says so when most of the ablations are trivial
            if _abl_warnings and _abl_warnings[0].startswith("CRITICAL:"):
                _ablation_refine_hint = (
                    "\n\n## ABLATION QUALITY ASSESSMENT (CRITICAL)\n"
                    "STRONG RECOMMENDATION: Choose REFINE.\n"
                    "Warnings:\n" + "\n".join(f"- {w}" for w in _abl_warnings) + "\n"
                )
                logger.warning("Recommending REFINE. %s", _abl_warnings[0])
        except Exception:  # noqa: BLE001
            pass

    if llm is not None:
        _pm = prompts or PromptManager()
        _overlay = _get_evolution_overlay(run_dir, "research_decision")
        sp = _pm.for_stage("research_decision", evolution_overlay=_overlay, analysis=analysis)
        _user = sp.user + _degenerate_hint + _diagnosis_hint + _ablation_refine_hint
        _user += statements_block(
            _safe_json_loads(_read_prior_artifact(run_dir, "experiment_summary.json") or "", {})
        )
        resp = _chat_with_prompt(llm, sp.system, _user)
        decision_md = _challenge_decision(resp.content, stage_dir, run_dir, analysis, config, llm)
    else:
        decision_md = f"""# Research Decision

## Decision
PROCEED

## Justification
Current evidence suggests measurable progress with actionable limitations.

## Next Actions
- Build detailed paper outline
- Expand ablation and uncertainty analysis in writing

Generated: {_utcnow_iso()}
"""
    (stage_dir / "decision.md").write_text(decision_md, encoding="utf-8")

    # --- Extract structured decision ---
    decision = _parse_decision(decision_md)

    # T3.1: Validate decision quality — check for minimum experiment rigor
    _quality_warnings: list[str] = []
    _dec_lower = decision_md.lower()
    if "baseline" not in _dec_lower and "control" not in _dec_lower:
        _quality_warnings.append("Decision text does not mention baselines")
    if "seed" not in _dec_lower and "replicat" not in _dec_lower and "run" not in _dec_lower:
        _quality_warnings.append("Decision text does not mention multi-seed/replicate runs")
    if "metric" not in _dec_lower and "accuracy" not in _dec_lower and "loss" not in _dec_lower:
        _quality_warnings.append("Decision text does not mention evaluation metrics")
    if _quality_warnings:
        logger.warning("T3.1: Decision quality warnings: %s", _quality_warnings)

    decision_payload = {
        "decision": decision,
        "raw_text_excerpt": decision_md[:500],
        "quality_warnings": _quality_warnings,
        "generated": _utcnow_iso(),
    }
    (stage_dir / "decision_structured.json").write_text(
        json.dumps(decision_payload, indent=2), encoding="utf-8"
    )
    logger.info("Research decision: %s", decision)

    return StageResult(
        stage=Stage.RESEARCH_DECISION,
        status=StageStatus.DONE,
        artifacts=(
            "decision.md",
            "decision_structured.json",
            *(p.name for p in stage_dir.glob("decision_challenge.json")),
        ),
        evidence_refs=("stage-15/decision.md",),
        decision=decision,
    )
