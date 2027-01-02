"""Rollback helpers for PIVOT/REFINE: decision history, stage versioning, best-run promotion.

Extracted from pipeline/runner.py as part of the Phase 2 runner split.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

from berb.config import RCConfig
from berb.pipeline._domain import is_numerical_study
from berb.pipeline._io_helpers import _is_from_dropped_hypothesis
from berb.pipeline.stages import Stage

logger = logging.getLogger(__name__)


# ============================================================================
# Helpers
# ============================================================================


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _consecutive_empty_metrics(run_dir: Path, pivot_count: int) -> bool:
    """Check if the current and previous REFINE cycles both produced empty metrics."""
    current = run_dir / "stage-14" / "experiment_summary.json"
    if not current.exists():
        for _v in range(pivot_count + 1, 0, -1):
            alt = run_dir / f"stage-14_v{_v}" / "experiment_summary.json"
            if alt.exists():
                current = alt
                break
    prev = run_dir / f"stage-14_v{pivot_count}" / "experiment_summary.json"
    for path in (current, prev):
        if not path.exists():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            has_metrics = False
            ms = data.get("metrics_summary", {})
            if isinstance(ms, dict) and ms:
                has_metrics = True
            br = data.get("best_run", {})
            if isinstance(br, dict) and br.get("metrics"):
                has_metrics = True
            if has_metrics:
                return False
        except (json.JSONDecodeError, OSError, AttributeError):
            return False
    return True


# ==== Quality helpers for iterative pipeline ====


def read_pivot_count(run_dir: Path) -> int:
    """Read how many PIVOT/REFINE decisions have been made so far."""
    history_path = run_dir / "decision_history.json"
    if not history_path.exists():
        return 0
    try:
        data = json.loads(history_path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return len(data)
    except (json.JSONDecodeError, OSError):
        pass
    return 0


def record_decision_history(
    run_dir: Path, decision: str, rollback_target: Stage, attempt: int
) -> None:
    """Append a decision event to the history log."""
    history_path = run_dir / "decision_history.json"
    history: list[dict[str, object]] = []
    if history_path.exists():
        try:
            data = json.loads(history_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                history = data
        except (json.JSONDecodeError, OSError):
            pass
    history.append(
        {
            "decision": decision,
            "rollback_target": rollback_target.name,
            "rollback_stage_num": int(rollback_target),
            "attempt": attempt,
            "timestamp": _utcnow_iso(),
        }
    )
    history_path.write_text(json.dumps(history, indent=2), encoding="utf-8")


def _version_rollback_stages(run_dir: Path, rollback_target: Stage, attempt: int) -> None:
    """Rename stage directories that will be overwritten by a PIVOT/REFINE."""
    from berb.pipeline.stages import Stage as _Stage

    rollback_num = int(rollback_target)
    decision_num = int(_Stage.RESEARCH_DECISION)

    for stage_num in range(rollback_num, decision_num + 1):
        stage_dir = run_dir / f"stage-{stage_num:02d}"
        version_dir = run_dir / f"stage-{stage_num:02d}_v{attempt}"
        if stage_dir.exists():
            if version_dir.exists():
                # From before a --from-stage re-run restarted the attempt count.
                version_dir.rename(_superseded_path(run_dir, version_dir.name))
            stage_dir.rename(version_dir)
        # Repair attempts belong to the attempt being archived; left in place,
        # stage-14_repair_vK outranks the re-run stage-14 for every reader.
        for repair_dir in sorted(run_dir.glob(f"stage-{stage_num:02d}_repair_v*")):
            version_dir.mkdir(exist_ok=True)
            repair_dir.rename(version_dir / repair_dir.name.split("_", 1)[1])

    # The archived stages are no longer done: without this, a stage failing
    # right after the rollback leaves the checkpoint at RESEARCH_DECISION and
    # --resume jumps to paper writing on the archived results (PC-5).
    from berb.pipeline.checkpoint import forget_completed

    forget_completed(run_dir, range(rollback_num, decision_num + 1))


def _superseded_path(run_dir: Path, name: str) -> Path:
    """A free ``superseded/<name>-K`` path; no reader globs that directory."""
    k = 1
    while (dest := run_dir / "superseded" / f"{name}-{k}").exists():
        k += 1
    dest.parent.mkdir(exist_ok=True)
    return dest


def supersede_from_stage(run_dir: Path, from_stage: Stage) -> Path | None:
    """Move the outputs of *from_stage* and every later stage out of readers' reach.

    ``berb run --from-stage N`` re-runs stage N onward in an existing run
    directory. Left in place, the previous attempt's ``stage-NN*`` dirs stay
    visible to ``_find_prior_file``, which ranks a higher stage first, so a
    re-run stage 12 read the old ``stage-14_repair_vK/experiment/`` instead of
    the stage-10 code it was meant to run. Renaming them ``stage-NN_vK`` the way
    a rollback does is not enough, because the stage number dominates that
    rank; they go under ``superseded/`` instead, which no reader globs.
    ``decision_history.json`` goes with them when stage 15 is re-run, so the
    new attempt gets its full PIVOT/REFINE budget, and so do the promoted best
    results when stage 14 is, since readers prefer them over the new ones.
    Returns the directory they were moved to, or None if there were none.
    """
    from berb.pipeline._io_helpers import _stage_rank
    from berb.pipeline.checkpoint import forget_completed

    stale = [
        d for d in run_dir.glob("stage-*") if d.is_dir() and _stage_rank(d)[0] >= int(from_stage)
    ]
    if not stale:
        return None
    dest = _superseded_path(run_dir, f"from-stage-{int(from_stage):02d}")
    dest.mkdir()
    for d in stale:
        d.rename(dest / d.name)
    root_files = ["decision_history.json"] if from_stage <= Stage.RESEARCH_DECISION else []
    if from_stage <= Stage.RESULT_ANALYSIS:
        root_files += ["experiment_summary_best.json", "analysis_best.md"]
    for name in root_files:
        if (run_dir / name).exists():
            (run_dir / name).rename(dest / name)
    forget_completed(run_dir, range(int(from_stage), max(int(s) for s in Stage) + 1))
    return dest


def _promote_best_stage14(run_dir: Path, config: RCConfig) -> None:
    """After forced PROCEED, promote the best stage-14 experiment.

    Scans all stage-14* directories, scores them by primary metric,
    and copies the best results into stage-14/.
    """
    import shutil as _shutil

    if is_numerical_study(config.research.topic):
        return  # no value of the metric is better: the latest experiment counts

    metric_key = config.experiment.metric_key or "primary_metric"
    metric_dir = config.experiment.metric_direction or "maximize"

    candidates: list[tuple[float, Path]] = []
    for d in sorted(run_dir.glob("stage-14*")):
        summary_path = d / "experiment_summary.json"
        if not summary_path.exists() or _is_from_dropped_hypothesis(run_dir, d):
            continue
        try:
            data = json.loads(summary_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        ms = data.get("metrics_summary", {})
        pm_val: float | None = None
        if metric_key in ms:
            _v = ms[metric_key]
            try:
                pm_val = float(_v["mean"] if isinstance(_v, dict) else _v)
            except (TypeError, ValueError, KeyError):
                pass
        if pm_val is None:
            for k, v in ms.items():
                if metric_key in k:
                    try:
                        pm_val = float(v["mean"] if isinstance(v, dict) else v)
                    except (TypeError, ValueError, KeyError):
                        pass
                    break
        if pm_val is not None:
            candidates.append((pm_val, d))

    if not candidates:
        return

    current_dir = run_dir / "stage-14"
    candidates.sort(key=lambda x: x[0], reverse=(metric_dir == "maximize"))

    if metric_dir == "minimize" and len(candidates) > 1:
        _bv, _bd = candidates[0]
        _sv = candidates[1][0]
        if 0 < _bv < _sv * 1e-3:
            logger.warning(
                "BUG-226: Degenerate best value %.6g is >1000x smaller than "
                "second-best %.6g — skipping degenerate iteration %s",
                _bv,
                _sv,
                _bd.name,
            )
            candidates.pop(0)

    best_val, best_dir = candidates[0]
    _best_src = best_dir / "experiment_summary.json"
    if _best_src.exists():
        _shutil.copy2(_best_src, run_dir / "experiment_summary_best.json")
        _best_analysis = best_dir / "analysis.md"
        if _best_analysis.exists():
            _shutil.copy2(_best_analysis, run_dir / "analysis_best.md")

    if best_dir == current_dir:
        return

    current_summary = current_dir / "experiment_summary.json"
    best_summary = best_dir / "experiment_summary.json"
    if best_summary.exists():
        current_dir.mkdir(parents=True, exist_ok=True)
        _shutil.copy2(best_summary, current_summary)
        for fname in [
            "analysis.md",
            "results_table.tex",
            "figure_plan.json",
            "figure_plan_final.json",
        ]:
            src = best_dir / fname
            if src.exists():
                _shutil.copy2(src, current_dir / fname)
        best_charts = best_dir / "charts"
        current_charts = current_dir / "charts"
        if best_charts.is_dir():
            if current_charts.is_dir():
                _shutil.rmtree(current_charts)
            _shutil.copytree(best_charts, current_charts)


def _check_experiment_quality(run_dir: Path, pivot_count: int) -> tuple[bool, str]:
    """Quality gate before forced PROCEED.

    Returns (ok, message). ok=False means experiment results have critical
    quality issues.
    """
    summary_path = run_dir / "experiment_summary_best.json"
    if not summary_path.exists():
        summary_path = run_dir / "stage-14" / "experiment_summary.json"
    if not summary_path.exists():
        for v in range(pivot_count, 0, -1):
            alt = run_dir / f"stage-14_v{v}" / "experiment_summary.json"
            if alt.exists():
                summary_path = alt
                break

    if not summary_path.exists():
        return False, "No experiment_summary.json found — no metrics produced"

    try:
        data = json.loads(summary_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return False, "experiment_summary.json is malformed"

    ms = data.get("metrics_summary", {})
    if isinstance(ms, dict):
        values: list[float] = []
        for _k, v in ms.items():
            if isinstance(v, (int, float)):
                values.append(float(v))
            elif isinstance(v, dict) and "mean" in v:
                _mv = v["mean"]
                if isinstance(_mv, (int, float)):
                    values.append(float(_mv))
        if values and all(v == 0.0 for v in values):
            return False, "All experiment metrics are zero — experiments likely failed"

    ablation_warnings = data.get("ablation_warnings", [])
    conditions = data.get("condition_summaries", data.get("condition_metrics", {}))
    if isinstance(conditions, dict) and len(conditions) >= 2:
        primary_values: list[float] = []
        for _cond_name, cond_data in conditions.items():
            if isinstance(cond_data, dict):
                _metrics = cond_data.get("metrics", cond_data)
                pm = _metrics.get("primary_metric", _metrics.get("primary_metric_mean"))
                if isinstance(pm, (int, float)):
                    primary_values.append(float(pm))
        if len(primary_values) >= 2 and len(set(primary_values)) == 1:
            return False, (
                f"All {len(primary_values)} conditions have identical primary_metric "
                f"({primary_values[0]}) — condition implementations are likely broken"
            )

    if isinstance(ablation_warnings, list) and len(ablation_warnings) >= 3:
        return False, (
            f"{len(ablation_warnings)} ablation warnings — most conditions "
            f"produce identical results"
        )

    empty = data.get("empty_result_warnings", [])
    if empty and isinstance(conditions, dict) and len(empty) * 2 >= len(conditions):
        return False, f"{len(empty)} of {len(conditions)} conditions scored exactly 0"

    quality = data.get("analysis_quality", data.get("quality_score"))
    if isinstance(quality, (int, float)) and quality < 3.0:
        return False, f"Analysis quality score {quality}/10 — below minimum threshold"

    return True, "Quality checks passed"
