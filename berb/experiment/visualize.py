"""Charts that need no model: the fallback of the figure agent, and run diagnostics.

The look, the standard charts and the saving belong to ``figure_agent/figure_kit.py``.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from berb.agents.figure_agent import figure_kit
from berb.agents.figure_agent.figure_kit import COLORS, FIGURE_WIDTH
from berb.agents.figure_agent.style_config import MAX_BARS, is_result_metric, metric_value

logger = logging.getLogger(__name__)

try:
    import matplotlib  # noqa: F401

    HAS_MATPLOTLIB = True
except ImportError:
    HAS_MATPLOTLIB = False

_BETTER, _WORSE = COLORS[0], COLORS[1]  # blue and red: green against red is not safe


def _shorten_label(name: str, max_len: int = 22) -> str:
    """Shorten a metric label for chart readability."""
    if len(name) <= max_len:
        return name
    return name[: max_len - 1] + "\u2026"


def _format_cond_name(name: str) -> str:
    """Format condition name for display: underscores → spaces, title case."""
    return name.replace("_", " ").title()


def _save(fig: Any, path: Path) -> Path:
    figure_kit.save(fig, path)
    logger.info("Saved chart: %s", path)
    return path


# ---------------------------------------------------------------------------
# 1. Condition comparison
# ---------------------------------------------------------------------------


def plot_condition_comparison(
    condition_summaries: dict[str, dict[str, Any]],
    output_path: Path,
    *,
    metric_key: str = "primary_metric",
) -> Path | None:
    """The primary metric of every condition, with its 95% interval."""
    if not HAS_MATPLOTLIB:
        return None
    rows: list[tuple[str, float, float, float]] = []
    for cond, info in condition_summaries.items():
        value = metric_value(info.get("metrics") or {}, metric_key)
        if value is not None:
            low, high = info.get("ci95_low"), info.get("ci95_high")
            rows.append(
                (
                    cond,
                    value,
                    value if low is None else float(low),
                    value if high is None else float(high),
                )
            )
    if not rows or len(rows) > MAX_BARS:
        return None
    names, values, lows, highs = (list(column) for column in zip(*rows, strict=True))
    quantity = metric_key.replace("_", " ")
    return _save(figure_kit.comparison(names, values, lows, highs, quantity=quantity), output_path)


# ---------------------------------------------------------------------------
# 2. Metric heatmap — condition × metric matrix
# ---------------------------------------------------------------------------


def plot_metric_heatmap(
    condition_summaries: dict[str, dict[str, Any]],
    output_path: Path,
    *,
    max_metrics: int = 8,
) -> Path | None:
    """Every metric of every condition; a missing value stays blank."""
    if not HAS_MATPLOTLIB or not 2 <= len(condition_summaries) <= MAX_BARS:
        return None
    metrics = sorted(
        {
            key.removesuffix("_mean")
            for info in condition_summaries.values()
            for key in info.get("metrics", {})
            if is_result_metric(key) and not key.endswith("_std")
        }
    )[:max_metrics]
    if len(metrics) < 2:
        return None
    table = [
        [metric_value(info.get("metrics") or {}, m) for m in metrics]
        for info in condition_summaries.values()
    ]
    labels = [_shorten_label(m) for m in metrics]
    return _save(figure_kit.heatmap(list(condition_summaries), labels, table), output_path)


# ---------------------------------------------------------------------------
# 3. Ablation delta chart — horizontal bars showing improvement over baseline
# ---------------------------------------------------------------------------


def plot_ablation_deltas(
    condition_summaries: dict[str, dict[str, Any]],
    output_path: Path,
    *,
    metric_key: str = "primary_metric",
    baseline_name: str = "",
    higher_is_better: bool = True,
) -> Path | None:
    """Horizontal bar chart showing delta from baseline for each ablation.

    Bars go left (worse) or right (better) from zero.
    """
    if not HAS_MATPLOTLIB or not condition_summaries:
        return None

    plt = figure_kit.use_style()

    # Find baseline
    cond_keys = list(condition_summaries.keys())
    if baseline_name:
        base_key = baseline_name
    else:
        # Heuristic: pick "baseline", "heuristic_baseline", or first condition
        for candidate in ["baseline", "heuristic_baseline", "random_baseline"]:
            if candidate in cond_keys:
                base_key = candidate
                break
        else:
            base_key = cond_keys[0]

    base_info = condition_summaries.get(base_key, {})
    base_m = base_info.get("metrics", {})
    base_val = metric_value(base_m, metric_key)

    if not base_val or len(condition_summaries) > MAX_BARS:
        return None

    names: list[str] = []
    deltas: list[float] = []
    for cond, info in condition_summaries.items():
        if cond == base_key:
            continue
        m = info.get("metrics", {})
        fval = metric_value(m, metric_key)
        if fval is None:
            continue
        pct = ((fval - base_val) / abs(base_val)) * 100
        names.append(_format_cond_name(cond))
        deltas.append(pct)

    if not names:
        return None

    # Sort by delta
    pairs = sorted(zip(deltas, names, strict=False), reverse=True)
    deltas, names = zip(*pairs, strict=False)
    deltas = list(deltas)
    names = list(names)

    fig, ax = plt.subplots(
        figsize=(FIGURE_WIDTH["single_column"], figure_kit.chart_height(len(names)))
    )
    y = range(len(names))
    colors = [_BETTER if (d > 0) == higher_is_better else _WORSE for d in deltas]
    bars = ax.barh(y, deltas, color=colors, height=0.62)
    ax.axvline(0, color=figure_kit.INK, lw=0.6)
    ax.bar_label(bars, [f"{d:+.3g}" for d in deltas], padding=3, fontsize=figure_kit.TICK_PT)
    ax.margins(x=0.2)
    ax.set_yticks(y, names)
    ax.tick_params(axis="y", length=0)
    quantity = metric_key.replace("_", " ")
    ax.set_xlabel(f"Change in {quantity} from {_format_cond_name(base_key)} (%)")
    ax.invert_yaxis()
    return _save(fig, output_path)


# ---------------------------------------------------------------------------
# 4. Metric trajectory — line chart across refinement iterations
# ---------------------------------------------------------------------------


def plot_metric_trajectory(
    runs: list[dict[str, Any]],
    metric_key: str,
    output_path: Path,
) -> Path | None:
    """Plot metric values across runs as a styled line chart with markers."""
    if not HAS_MATPLOTLIB or not runs:
        return None

    plt = figure_kit.use_style()

    values: list[float] = []
    labels: list[str] = []
    for i, r in enumerate(runs):
        m = r.get("metrics") or r.get("key_metrics") or {}
        if isinstance(m, dict) and metric_key in m:
            try:
                values.append(float(m[metric_key]))
                labels.append(r.get("run_id", f"Iter {i + 1}"))
            except (ValueError, TypeError):
                continue

    if len(values) < 2 or len(set(values)) == 1:
        return None  # no trajectory

    fig, ax = plt.subplots(figsize=(FIGURE_WIDTH["single_column"], 2.6))
    x = range(len(values))
    ax.plot(x, values, "o-")
    ax.set_xlabel("Refinement run")
    ax.set_ylabel(metric_key.replace("_", " "))
    few = len(labels) <= 8
    step = 1 if few else len(labels) // 8 + 1
    ax.set_xticks(
        list(x)[::step],
        [_shorten_label(lb, 15) for lb in labels[::step]],
        rotation=30,
        ha="right",
    )
    return _save(fig, output_path)


# ---------------------------------------------------------------------------
# 6. Pipeline execution timeline
# ---------------------------------------------------------------------------


def plot_pipeline_timeline(
    stage_results: list[dict[str, Any]],
    output_path: Path,
) -> Path | None:
    """Horizontal bar chart showing execution time per stage."""
    if not HAS_MATPLOTLIB or not stage_results:
        return None

    plt = figure_kit.use_style()

    labels: list[str] = []
    durations: list[float] = []
    colors: list[str] = []

    for r in stage_results:
        name = r.get("stage_name", r.get("stage", "?"))
        elapsed = r.get("elapsed_sec", 0)
        status = r.get("status", "done")
        labels.append(str(name))
        durations.append(float(elapsed) if elapsed else 1.0)
        colors.append(_BETTER if status == "done" else _WORSE)

    if not labels:
        return None

    fig, ax = plt.subplots(
        figsize=(FIGURE_WIDTH["double_column"], figure_kit.chart_height(len(labels)))
    )
    ax.barh(range(len(labels)), durations, color=colors, height=0.62)
    ax.set_yticks(range(len(labels)), labels)
    ax.set_xlabel("Time (s)")
    ax.invert_yaxis()
    return _save(fig, output_path)


# ---------------------------------------------------------------------------
# 7. Iteration score history
# ---------------------------------------------------------------------------


def plot_iteration_scores(
    scores: list[float | None],
    output_path: Path,
    *,
    threshold: float | None = 7.0,
) -> Path | None:
    """Line chart of quality scores across iterations."""
    if not HAS_MATPLOTLIB or not scores:
        return None

    plt = figure_kit.use_style()

    valid = [(i + 1, s) for i, s in enumerate(scores) if s is not None]
    if not valid:
        return None

    iters, vals = zip(*valid, strict=False)

    fig, ax = plt.subplots(figsize=(FIGURE_WIDTH["single_column"], 2.6))
    ax.plot(iters, vals, "o-")
    if threshold is not None:
        ax.axhline(threshold, color=figure_kit.INK, ls="--", lw=0.8)
        ax.annotate(f"threshold {threshold:g}", (iters[0], threshold), va="bottom")
    ax.set_xlabel("Revision round")
    ax.set_xticks(iters)
    ax.set_ylabel("Review score of the kept draft (out of 10)")
    ax.set_ylim(0, 10)
    return _save(fig, output_path)


# ---------------------------------------------------------------------------
# 8. All-in-one: generate all charts from run directory
# ---------------------------------------------------------------------------


def generate_all_charts(
    run_dir: Path,
    output_dir: Path | None = None,
    *,
    metric_key: str = "val_loss",
    metric_direction: str = "minimize",
) -> list[Path]:
    """Scan run_dir and generate all applicable charts.

    Returns list of generated image paths.
    """
    if not HAS_MATPLOTLIB:
        logger.warning("matplotlib not available — skipping chart generation")
        return []

    if output_dir is None:
        output_dir = run_dir / "charts"
    output_dir.mkdir(parents=True, exist_ok=True)

    generated: list[Path] = []

    # Collect experiment runs
    runs: list[dict[str, Any]] = []
    from berb.pipeline._io_helpers import _is_archived_stage_path

    for stage_subdir in sorted(run_dir.glob("stage-*/runs")):
        if _is_archived_stage_path(stage_subdir):
            continue
        for run_file in sorted(stage_subdir.glob("*.json")):
            try:
                data = json.loads(run_file.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    runs.append(data)
            except (json.JSONDecodeError, OSError):
                continue

    # 1. Metric trajectory
    path = plot_metric_trajectory(runs, metric_key, output_dir / "metric_trajectory.png")
    if path:
        generated.append(path)

    # 2. Load experiment summary for condition-based charts
    # BUG-215: Also search stage-14* versioned dirs when stage-14/ is missing.
    summary_path = run_dir / "stage-14" / "experiment_summary.json"
    if not summary_path.exists():
        for _s14 in sorted(run_dir.glob("stage-14*"), reverse=True):
            _alt = _s14 / "experiment_summary.json"
            if _alt.exists():
                summary_path = _alt
                break
    if summary_path.exists():
        try:
            summary = json.loads(summary_path.read_text(encoding="utf-8"))

            cs = summary.get("condition_summaries", {})
            if cs:
                # 2a. Condition comparison (bar chart with CI)
                path = plot_condition_comparison(
                    cs,
                    output_dir / "method_comparison.png",
                    metric_key=metric_key,
                )
                if path:
                    generated.append(path)

                # 2b. Ablation delta chart (horizontal bars)
                path = plot_ablation_deltas(
                    cs,
                    output_dir / "ablation_analysis.png",
                    metric_key=metric_key,
                    higher_is_better=(metric_direction != "minimize"),
                )
                if path:
                    generated.append(path)

                # 2c. Metric heatmap (condition × metric)
                path = plot_metric_heatmap(
                    cs,
                    output_dir / "metric_heatmap.png",
                )
                if path:
                    generated.append(path)

        except (json.JSONDecodeError, OSError):
            pass

    # 3. Refinement scores (stage 19 revision_log.json): the kept draft's
    # trajectory, i.e. the baseline plus accepted rounds; rejected drafts are discarded.
    iter_path = run_dir / "stage-19" / "revision_log.json"
    if iter_path.exists():
        try:
            log = json.loads(iter_path.read_text(encoding="utf-8"))
            scores = [log["baseline"]["overall"]] + [
                r["after"]["overall"]
                for r in log.get("rounds", [])
                if r.get("after") and str(r.get("outcome", "")).startswith("accepted")
            ]
            path = plot_iteration_scores(
                scores,
                output_dir / "iteration_scores.png",
                threshold=None,
            )
            if path:
                generated.append(path)
        except (json.JSONDecodeError, OSError, KeyError, TypeError):
            pass

    logger.info("Generated %d chart(s) in %s", len(generated), output_dir)
    return generated
