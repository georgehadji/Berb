"""CodeGen Agent — generates visualization code for each figure.

Takes the Planner's figure specifications and experiment data, then
generates either:
  - Standalone Python scripts (Matplotlib/Seaborn) — run by Renderer
  - LaTeX code (TikZ/PGFPlots) — embedded directly in the paper

Architecture follows Visual ChatGPT (Wu et al., 2023): the LLM acts
as a *controller* calling deterministic render tools instead of
generating pixels directly.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from berb.agents.base import AgentStepResult, BaseAgent
from berb.agents.figure_agent.style_config import (
    DEFAULT_FIGURE_HEIGHT,
    FIGURE_RULES,
    FIGURE_WIDTH,
    MAX_BARS,
    SENIOR_ROLE,
    get_style_preamble,
    is_result_metric,
    metric_value,
)
from berb.utils.sanitize import sanitize_figure_id
from berb.utils.thinking_tags import strip_thinking_tags

logger = logging.getLogger(__name__)

MAX_NAMES = 200  # condition names shown to the model


# ---------------------------------------------------------------------------
# Degenerate data detection
# ---------------------------------------------------------------------------


def _is_degenerate_data(values: list[float]) -> bool:
    """Return True if data values are too degenerate to produce a useful chart.

    Rejects: empty lists, all-zero, all-identical, or single-value data.
    """
    if not values or len(values) < 1:
        return True
    if all(v == 0 for v in values):
        return True
    if len(values) >= 2 and len({round(v, 6) for v in values}) <= 1:
        return True
    return False


# ---------------------------------------------------------------------------
# Metric name humanization
# ---------------------------------------------------------------------------

_METRIC_DISPLAY_NAMES: dict[str, str] = {
    "primary_metric": "Performance",
    "accuracy": "Accuracy (%)",
    "loss": "Loss",
    "f1_score": "F1 Score",
    "precision": "Precision",
    "recall": "Recall",
    "reward": "Reward",
    "return": "Return",
    "mse": "MSE",
    "mae": "MAE",
    "rmse": "RMSE",
    "bleu": "BLEU",
    "rouge": "ROUGE",
    "perplexity": "Perplexity",
    "auc": "AUC",
}


def _humanize_label(raw: str) -> str:
    """Convert raw metric names like 'primary_metric' to human-readable labels."""
    if not raw:
        return ""
    low = raw.lower().strip()
    if low in _METRIC_DISPLAY_NAMES:
        return _METRIC_DISPLAY_NAMES[low]
    # Convert snake_case to Title Case
    return raw.replace("_", " ").title()


# ---------------------------------------------------------------------------
# Built-in chart templates
# ---------------------------------------------------------------------------

# A template is the data and one call, so a figure can be redrawn or restyled by hand.
_CALLS = {
    "comparison": """
conditions = {conditions}
values = {values}
ci_low = {ci_low}
ci_high = {ci_high}

fig = figure_kit.comparison(conditions, values, ci_low, ci_high, quantity={quantity}, width={width})
""",
    "small_multiples": """
conditions = {conditions}
metrics = {metrics}
table = {table}

fig = figure_kit.small_multiples(conditions, metrics, table, width={width})
""",
    "heatmap": """
conditions = {conditions}
metrics = {metrics}
table = {table}

fig = figure_kit.heatmap(conditions, metrics, table, width={width})
""",
}

_TEMPLATES: dict[str, str] = {
    "bar_comparison": "comparison",
    "ablation_grouped": "comparison",
    "grouped_bar": "small_multiples",
    "heatmap": "heatmap",
}


def _script(call: str, output_path: str, **data: Any) -> str:
    body = _CALLS[call].format(**{name: repr(value) for name, value in data.items()})
    return (
        f"{get_style_preamble()}\n{body}"
        f"fig.savefig({output_path!r})\nplt.close(fig)\nprint('Saved:', {output_path!r})\n"
    )


class CodeGenAgent(BaseAgent):
    """Generates visualization code (Python or LaTeX) for each planned figure.

    Supports two output formats:
      - ``"python"`` (default): Matplotlib/Seaborn scripts executed by Renderer
      - ``"latex"``: TikZ/PGFPlots code embedded directly in the paper
    """

    name = "figure_codegen"

    def __init__(
        self, llm: Any, *, output_format: str = "python", use_docker: bool = False
    ) -> None:
        super().__init__(llm)
        self._output_format = output_format  # "python" or "latex"
        self._use_docker = use_docker  # BUG-60: generate Docker paths when True

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def execute(self, context: dict[str, Any]) -> AgentStepResult:
        """Generate plotting scripts for all planned figures.

        Context keys:
            figures (list[dict]): Figure plan from Planner
            experiment_results (dict): Raw experiment data
            condition_summaries (dict): Per-condition aggregated stats
            metrics_summary (dict): Per-metric aggregated stats
            metric_key (str): Primary metric name
            output_dir (str): Directory for output scripts
            critic_feedback (list[dict], optional): Previous Critic feedback
        """
        try:
            figures = context.get("figures", [])
            experiment_results = context.get("experiment_results", {})
            condition_summaries = context.get("condition_summaries", {})
            metrics_summary = context.get("metrics_summary", {})
            metric_key = context.get("metric_key", "primary_metric")
            output_dir = context.get("output_dir", "charts")
            critic_feedback = context.get("critic_feedback", [])

            scripts: list[dict[str, Any]] = []

            for fig_spec in figures:
                # BUG-36: skip non-dict entries (LLM may return strings)
                if not isinstance(fig_spec, dict):
                    self.logger.warning("Skipping non-dict fig_spec: %s", type(fig_spec))
                    continue
                figure_id = fig_spec.get("figure_id", "unknown")
                chart_type = fig_spec.get("chart_type", "bar_comparison")

                # Check for critic feedback on this specific figure
                fig_feedback = None
                for fb in critic_feedback:
                    # BUG-FIX: guard against non-dict entries in feedback
                    if isinstance(fb, dict) and fb.get("figure_id") == figure_id:
                        fig_feedback = fb
                        break

                script = self._generate_script(
                    fig_spec=fig_spec,
                    chart_type=chart_type,
                    condition_summaries=condition_summaries,
                    metrics_summary=metrics_summary,
                    experiment_results=experiment_results,
                    metric_key=metric_key,
                    output_dir=output_dir,
                    critic_feedback=fig_feedback,
                )

                scripts.append(
                    {
                        "figure_id": figure_id,
                        "chart_type": chart_type,
                        "script": script,
                        "output_filename": f"{figure_id}.png",
                        "title": fig_spec.get("title", ""),
                        "caption": fig_spec.get("caption", ""),
                        "section": fig_spec.get("section", "results"),
                        "width": fig_spec.get("width", "single_column"),
                    }
                )

            return self._make_result(True, data={"scripts": scripts})
        except Exception as exc:
            self.logger.error("CodeGen failed: %s", exc)
            return self._make_result(False, error=str(exc))

    # ------------------------------------------------------------------
    # Script generation
    # ------------------------------------------------------------------

    def _generate_script(
        self,
        *,
        fig_spec: dict[str, Any],
        chart_type: str,
        condition_summaries: dict[str, Any],
        metrics_summary: dict[str, Any],
        experiment_results: dict[str, Any],
        metric_key: str,
        output_dir: str,
        critic_feedback: dict[str, Any] | None,
    ) -> str:
        """Generate a plotting script for a single figure."""
        figure_id = sanitize_figure_id(fig_spec.get("figure_id", "figure"))
        # BUG-20: Use absolute path to avoid CWD-relative savefig errors
        # BUG-60: When running in Docker, use container path directly so
        # renderer doesn't need fragile regex rewriting of host paths.
        if self._use_docker:
            output_path = f"/workspace/output/{figure_id}.png"
        else:
            # Forward slashes: "\U" in a Windows path is a syntax error in the script.
            output_path = (Path(output_dir) / f"{figure_id}.png").resolve().as_posix()
        y_label = fig_spec.get("y_label", "")
        width_key = fig_spec.get("width", "single_column")
        # BUG-FIX: LLM may return data_source as a plain string (e.g.
        # "condition_comparison") instead of a dict.  Normalize to dict.
        _raw_ds = fig_spec.get("data_source", {})
        if isinstance(_raw_ds, str):
            data_source = {"type": _raw_ds}
        elif isinstance(_raw_ds, dict):
            data_source = _raw_ds
        else:
            data_source = {}

        width = FIGURE_WIDTH.get(width_key, FIGURE_WIDTH["single_column"])
        height = DEFAULT_FIGURE_HEIGHT

        # Try template-based generation first
        if chart_type in _TEMPLATES and not critic_feedback:
            script = self._fill_template(
                chart_type=chart_type,
                data_source=data_source,
                condition_summaries=condition_summaries,
                metrics_summary=metrics_summary,
                metric_key=metric_key,
                output_path=output_path,
                y_label=y_label,
                width=width,
            )
            if script:
                return script

        # Fall back to LLM-generated script
        return self._llm_generate_script(
            fig_spec=fig_spec,
            chart_type=chart_type,
            condition_summaries=condition_summaries,
            metrics_summary=metrics_summary,
            experiment_results=experiment_results,
            metric_key=metric_key,
            output_path=output_path,
            width=width,
            height=height,
            critic_feedback=critic_feedback,
        )

    def _fill_template(
        self,
        *,
        chart_type: str,
        data_source: dict[str, Any],
        condition_summaries: dict[str, Any],
        metrics_summary: dict[str, Any],
        metric_key: str,
        output_path: str,
        y_label: str,
        width: float,
    ) -> str:
        """Script for a standard chart; empty if the data does not suit it."""
        summaries = {c: d for c, d in condition_summaries.items() if isinstance(d, dict)}
        call = _TEMPLATES[chart_type]
        if call == "comparison":
            metric = str(data_source.get("metric", metric_key))
            return self._fill_comparison(
                summaries, metric, metric_key, output_path=output_path, label=y_label, width=width
            )

        if call == "small_multiples":
            # BUG-37: the LLM may nest lists in metrics
            raw = data_source.get("metrics", [])
            metrics: list[str] = []
            for item in raw if isinstance(raw, list) else []:
                metrics.extend(map(str, item if isinstance(item, list) else [item]))
        else:
            metrics = [m for m in metrics_summary if is_result_metric(m)]
        metrics = metrics[: 5 if call == "small_multiples" else 8]
        if len(metrics) < 2 or not 2 <= len(summaries) <= MAX_BARS:
            return ""

        # A missing value stays None and is not drawn. Zero would be a false result.
        table = [
            [metric_value(d.get("metrics") or {}, m) for m in metrics] for d in summaries.values()
        ]
        if _is_degenerate_data([v for row in table for v in row if v is not None]):
            logger.warning("Skipping degenerate %s: all values are identical or zero", chart_type)
            return ""
        return _script(
            call,
            output_path,
            conditions=list(summaries),
            metrics=metrics,
            table=table,
            width=FIGURE_WIDTH["double_column"],
        )

    def _fill_comparison(
        self,
        summaries: dict[str, dict[str, Any]],
        metric: str,
        metric_key: str,
        *,
        output_path: str,
        label: str,
        width: float,
    ) -> str:
        """Script that compares one metric over the conditions."""
        metric = metric.removesuffix("_mean")
        # The stored interval belongs to the primary metric.
        has_interval = metric == metric_key.removesuffix("_mean")
        rows: list[tuple[str, float, float, float]] = []
        for cond, summary in summaries.items():
            value = metric_value(summary.get("metrics") or {}, metric)
            if value is None:
                continue
            low = summary.get("ci95_low") if has_interval else None
            high = summary.get("ci95_high") if has_interval else None
            rows.append(
                (
                    cond,
                    value,
                    value if low is None else float(low),
                    value if high is None else float(high),
                )
            )
        if not rows or len(rows) > MAX_BARS:
            return ""
        conditions, values, ci_low, ci_high = (list(column) for column in zip(*rows, strict=True))
        if _is_degenerate_data(values):
            logger.warning("Skipping degenerate comparison: all values are identical or zero")
            return ""
        if not label or label.lower().replace("_", "") in ("primarymetric", "metric"):
            label = _humanize_label(metric)
        return _script(
            "comparison",
            output_path,
            conditions=conditions,
            values=values,
            ci_low=ci_low,
            ci_high=ci_high,
            quantity=label,
            width=width,
        )

    # ------------------------------------------------------------------
    # LLM-based script generation
    # ------------------------------------------------------------------

    def _llm_generate_script(
        self,
        *,
        fig_spec: dict[str, Any],
        chart_type: str,
        condition_summaries: dict[str, Any],
        metrics_summary: dict[str, Any],
        experiment_results: dict[str, Any],
        metric_key: str,
        output_path: str,
        width: float,
        height: float,
        critic_feedback: dict[str, Any] | None,
    ) -> str:
        """Generate a plotting script using LLM."""
        if self._output_format == "latex":
            return self._llm_generate_latex(
                fig_spec=fig_spec,
                chart_type=chart_type,
                condition_summaries=condition_summaries,
                metrics_summary=metrics_summary,
                metric_key=metric_key,
                width=width,
                height=height,
                critic_feedback=critic_feedback,
            )

        style_preamble = get_style_preamble()

        system_prompt = (
            f"{SENIOR_ROLE} Write one standalone Python script that draws the figure with "
            f"matplotlib.\n\n{FIGURE_RULES}\n\n"
            "SCRIPT RULES\n"
            "- Import only matplotlib, numpy, seaborn, the standard library and figure_kit.\n"
            "- Start with the given preamble. It sets fonts, sizes, colours and layout: do not "
            "override them, and do not call tight_layout() or pass bbox_inches.\n"
            "- `figure_kit.data()` returns the measured data as {condition: {'metrics': {name: "
            "value}, 'ci95_low': ..., 'ci95_high': ...}} for ALL conditions. The prompt shows "
            "only some. Read the values from it, and take parameters that are part of a "
            "condition's name from the name. The interval belongs to the primary metric only. "
            "Read no other file.\n"
            "- If the data cannot show what the specification asks for, draw what it can show. "
            "Never make up a value.\n"
            "- End with fig.savefig(<output path>) and plt.close(fig).\n\n"
            "Return only the script, without explanation or <think> tags."
        )

        # A sample is enough: the script reads the full data from figure_kit.data().
        names = list(condition_summaries)
        sample = {
            cond: {
                "metrics": {
                    k: v
                    for k, v in (summary.get("metrics") or {}).items()
                    if k.startswith(metric_key) or is_result_metric(k)
                },
                "ci95_low": summary.get("ci95_low"),
                "ci95_high": summary.get("ci95_high"),
            }
            for cond, summary in list(condition_summaries.items())[:10]
            if isinstance(summary, dict)
        }

        user_prompt = (
            f"Preamble:\n```python\n{style_preamble}\n```\n\n"
            f"Figure specification:\n{json.dumps(fig_spec, indent=2)}\n\n"
            f"Primary metric: {metric_key}\n"
            f"All {len(names)} conditions: {', '.join(names[:MAX_NAMES])}"
            f"{' ...' if len(names) > MAX_NAMES else ''}\n\n"
            f"Data of the first {len(sample)}:\n{json.dumps(sample, indent=2, default=str)}\n\n"
            f"Output path: {output_path}\n"
            f"Figure width: {width} in. Choose the height; {height} in suits one panel.\n"
        )

        if critic_feedback:
            user_prompt += (
                f"\n\nPREVIOUS ATTEMPT FAILED REVIEW. Fix these issues:\n"
                f"{json.dumps(critic_feedback.get('issues', []), indent=2)}\n"
            )

        raw = self._chat(system_prompt, user_prompt, max_tokens=4096, temperature=0.3)

        # Strip reasoning model thinking tags before parsing
        raw = strip_thinking_tags(raw)

        # Strip markdown fences
        script = self._strip_fences(raw)

        # Ensure style preamble is present
        if "figure_kit" not in script:
            script = style_preamble + "\n\n" + script

        return script

    def _llm_generate_latex(
        self,
        *,
        fig_spec: dict[str, Any],
        chart_type: str,
        condition_summaries: dict[str, Any],
        metrics_summary: dict[str, Any],
        metric_key: str,
        width: float,
        height: float,
        critic_feedback: dict[str, Any] | None,
    ) -> str:
        """Generate LaTeX TikZ/PGFPlots code for a figure.

        This produces code that compiles directly in a LaTeX document that
        includes ``\\usepackage{pgfplots}`` and ``\\usepackage{tikz}``.
        """
        system_prompt = (
            f"{SENIOR_ROLE} Write LaTeX code that draws the figure with PGFPlots.\n\n"
            f"{FIGURE_RULES}\n\n"
            "CODE RULES\n"
            "- Use pgfplots (version ≥ 1.18) with \\pgfplotsset{compat=1.18}\n"
            "- All data values must be hardcoded in the LaTeX source\n"
            "- Wrap in a figure environment with \\caption and \\label\n"
            "- Width should be \\columnwidth or 0.48\\textwidth for single column\n"
            "- Do NOT include any <think> or </think> tags\n\n"
            "Return ONLY the LaTeX code, no explanation."
        )

        # Build data context
        data_context = {
            "conditions": list(condition_summaries.keys())[:10],
            "metric_key": metric_key,
        }
        for cond, cdata in list(condition_summaries.items())[:10]:
            if isinstance(cdata, dict):
                data_context[cond] = {
                    "metrics": {
                        k: v
                        for k, v in (cdata.get("metrics") or {}).items()
                        if k.startswith(metric_key) or is_result_metric(k)
                    },
                }

        user_prompt = (
            f"Chart type: {chart_type}\n"
            f"Figure specification:\n{json.dumps(fig_spec, indent=2)}\n\n"
            f"Experiment data:\n{json.dumps(data_context, indent=2, default=str)}\n\n"
            f"Figure dimensions: width={width}in, height={height}in\n"
        )

        if critic_feedback:
            user_prompt += (
                f"\n\nPREVIOUS ATTEMPT FAILED REVIEW. Fix these issues:\n"
                f"{json.dumps(critic_feedback.get('issues', []), indent=2)}\n"
            )

        raw = self._chat(system_prompt, user_prompt, max_tokens=4096, temperature=0.3)

        # Strip reasoning model thinking tags before parsing
        raw = strip_thinking_tags(raw)

        # Strip markdown fences (```latex ... ```)
        return self._strip_latex_fences(raw)

    @staticmethod
    def _strip_fences(text: str) -> str:
        """Remove markdown code fences from LLM output."""
        m = re.search(r"```(?:python)?\s*\n(.*?)```", text, re.DOTALL)
        if m:
            return m.group(1).strip()
        return text.strip()

    @staticmethod
    def _strip_latex_fences(text: str) -> str:
        """Remove markdown code fences from LaTeX LLM output."""
        m = re.search(r"```(?:latex|tex)?\s*\n(.*?)```", text, re.DOTALL)
        if m:
            return m.group(1).strip()
        return text.strip()
