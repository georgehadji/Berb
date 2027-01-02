"""Critic Agent — tri-modal review of rendered charts.

Reviews each chart on three dimensions (inspired by PlotGen):
1. **Numerical accuracy** — verifies plotted values match source data
2. **Text correctness** — checks labels, legends, captions are accurate
3. **Visual quality** — checks on the drawn figure, then a model that looks at the image
   (or reads the script, without a vision model)

Outputs pass/fail per figure with specific fix suggestions.
"""

from __future__ import annotations

import ast
import json
import logging
import re
from pathlib import Path
from typing import Any

from berb.agents.base import AgentStepResult, BaseAgent
from berb.agents.figure_agent.figure_kit import check_file
from berb.agents.figure_agent.style_config import FIGURE_RULES, SENIOR_ROLE

logger = logging.getLogger(__name__)


def _numbers_in(value: Any) -> list[float]:
    """Every number anywhere in a nested result structure."""
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list | tuple):
        return [n for item in value for n in _numbers_in(item)]
    if isinstance(value, int | float) and not isinstance(value, bool):
        return [float(value)]
    return []


def _plotted_decimals(script_code: str) -> list[str]:
    """Decimal literals in the script's lists and dicts, where charts keep their data.

    Whole numbers are left out: they are mostly positions and sizes.
    """
    try:
        tree = ast.parse(script_code)
    except (SyntaxError, ValueError):
        return []
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.List):
            items = list(node.elts)
        elif isinstance(node, ast.Dict):
            # "font.size" and the like are matplotlib settings
            items = [
                v
                for k, v in zip(node.keys, node.values, strict=True)
                if not (isinstance(k, ast.Constant) and re.match(r"[a-z]+\.[a-z]", str(k.value)))
            ]
        else:
            continue
        for item in items:
            if isinstance(item, ast.UnaryOp):
                item = item.operand
            if isinstance(item, ast.Constant) and isinstance(item.value, float):
                literal = ast.get_source_segment(script_code, item) or repr(item.value)
                if item.value % 1:
                    found.append(literal)
    return found


def _is_known(literal: str, known: list[float]) -> bool:
    """True if *literal* is a known number, also when rounded or given in percent."""
    value = float(literal)
    places = len(literal.partition(".")[2]) if "e" not in literal.lower() else 12
    slack = 0.5000001 * 10**-places
    return any(abs(abs(k) * scale - value) <= slack for k in known for scale in (1, 100))


class CriticAgent(BaseAgent):
    """Reviews rendered charts for accuracy and quality."""

    name = "figure_critic"

    def __init__(
        self,
        llm: Any,
        *,
        strict_mode: bool = False,
        vision_model: str = "",
    ) -> None:
        super().__init__(llm)
        self._strict = strict_mode
        self._vision_model = vision_model

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def execute(self, context: dict[str, Any]) -> AgentStepResult:
        """Review all rendered figures.

        Context keys:
            rendered (list[dict]): From Renderer — each has 'figure_id',
                'success', 'output_path', 'script_path', 'title', 'caption'
            scripts (list[dict]): From CodeGen — has the source scripts
            condition_summaries (dict): Source data for numerical verification
            metrics_summary (dict): Source metrics
            metric_key (str): Primary metric name
        """
        try:
            rendered = context.get("rendered", [])
            scripts = context.get("scripts", [])
            condition_summaries = context.get("condition_summaries", {})
            metrics_summary = context.get("metrics_summary", {})
            metric_key = context.get("metric_key", "primary_metric")

            # Build script lookup
            script_map: dict[str, dict[str, Any]] = {}
            for s in scripts:
                # BUG-38: skip non-dict entries
                if not isinstance(s, dict):
                    self.logger.warning("Skipping non-dict script entry: %s", type(s))
                    continue
                script_map[s.get("figure_id", "")] = s

            reviews: list[dict[str, Any]] = []
            all_passed = True

            for fig in rendered:
                # BUG-38: skip non-dict entries
                if not isinstance(fig, dict):
                    self.logger.warning("Skipping non-dict rendered entry: %s", type(fig))
                    continue
                figure_id = fig.get("figure_id", "unknown")
                if not fig.get("success"):
                    reviews.append(
                        {
                            "figure_id": figure_id,
                            "passed": False,
                            "issues": [
                                {
                                    "type": "render_failure",
                                    "message": fig.get("error", "Render failed"),
                                }
                            ],
                        }
                    )
                    all_passed = False
                    continue

                script_info = script_map.get(figure_id, {})
                script_code = script_info.get("script", "")

                review = self._review_figure(
                    figure_id=figure_id,
                    script_code=script_code,
                    fig_info=fig,
                    condition_summaries=condition_summaries,
                    metrics_summary=metrics_summary,
                    metric_key=metric_key,
                    experiment_results=context.get("experiment_results"),
                )
                reviews.append(review)
                if not review["passed"]:
                    all_passed = False

            passed_count = sum(1 for r in reviews if r["passed"])
            self.logger.info(
                "Critic review: %d/%d figures passed",
                passed_count,
                len(reviews),
            )

            return self._make_result(
                success=True,
                data={
                    "reviews": reviews,
                    "all_passed": all_passed,
                    "passed_count": passed_count,
                    "total_count": len(reviews),
                },
            )
        except Exception as exc:
            self.logger.error("Critic failed: %s", exc)
            return self._make_result(False, error=str(exc))

    # ------------------------------------------------------------------
    # Per-figure review
    # ------------------------------------------------------------------

    def _review_figure(
        self,
        *,
        figure_id: str,
        script_code: str,
        fig_info: dict[str, Any],
        condition_summaries: dict[str, Any],
        metrics_summary: dict[str, Any],
        metric_key: str,
        experiment_results: Any = None,
    ) -> dict[str, Any]:
        """Review a single rendered figure on four dimensions."""
        issues: list[dict[str, str]] = []

        # Dimension 1: Numerical accuracy
        num_issues = self._check_numerical_accuracy(
            script_code, condition_summaries, metric_key, [metrics_summary, experiment_results]
        )
        issues.extend(num_issues)

        # Dimension 2: what figure_kit measured on the drawn figure, else the script's text
        measured = self._measured_issues(fig_info.get("output_path", ""))
        issues.extend(
            self._check_text_correctness(script_code, fig_info) if measured is None else measured
        )

        # Dimension 3: Visual quality (LLM-based)
        quality_issues = self._check_visual_quality(script_code, fig_info)
        issues.extend(quality_issues)

        # Dimension 4: Rendered image validation (pixel-level)
        output_path = fig_info.get("output_path", "")
        if output_path and measured is None:  # thin lines on white look blank to it
            pixel_issues = self._check_rendered_image(output_path)
            issues.extend(pixel_issues)

        # A critical issue misleads; a major one is ugly or hard to read but true.
        severities = {i.get("severity") for i in issues}
        usable = "critical" not in severities
        passed = usable and "major" not in severities

        if self._strict:
            passed = len(issues) == 0

        return {
            "figure_id": figure_id,
            "passed": passed,
            "usable": usable,  # good enough to print if no redraw is better
            "issues": issues,
            "issue_count": len(issues),
        }

    # ------------------------------------------------------------------
    # Dimension 1: Numerical accuracy
    # ------------------------------------------------------------------

    def _check_numerical_accuracy(
        self,
        script_code: str,
        condition_summaries: dict[str, Any],
        metric_key: str,
        other_results: Any = None,
    ) -> list[dict[str, str]]:
        """Verify that data values in the script match source data."""
        issues: list[dict[str, str]] = []

        if not condition_summaries or not script_code:
            return issues

        # Extract expected values from condition summaries
        expected_values = set()
        for _cond, cdata in condition_summaries.items():
            if not isinstance(cdata, dict):
                continue
            metrics = cdata.get("metrics", {})
            for key in [metric_key, f"{metric_key}_mean"]:
                val = metrics.get(key)
                if val is not None:
                    try:
                        expected_values.add(round(abs(float(val)), 4))
                    except (ValueError, TypeError):
                        pass

        if not expected_values:
            return issues

        # Check for degenerate data (all identical or all zero)
        vals_list = sorted(expected_values)
        if len(vals_list) >= 2 and len({round(v, 6) for v in vals_list}) <= 1:
            issues.append(
                {
                    "type": "numerical_accuracy",
                    "severity": "critical",
                    "message": "All expected metric values are identical — chart will be uninformative",
                }
            )
        if all(v == 0 for v in vals_list):
            issues.append(
                {
                    "type": "numerical_accuracy",
                    "severity": "critical",
                    "message": "All expected metric values are zero — chart will show no meaningful data",
                }
            )

        # A figure may show a subset or another metric, so ask whether the numbers it
        # plots are real, not whether every primary value is in it.
        known = _numbers_in([condition_summaries, other_results])
        plotted = _plotted_decimals(script_code)
        unknown = [p for p in plotted if not _is_known(p, known)]
        if plotted:
            wrong = len(unknown) > len(plotted) / 2
        elif "figure_kit.data(" in script_code:
            wrong = False  # the script reads the measured values themselves
        else:
            literals = {float(n) for n in re.findall(r"\d+(?:\.\d+)?(?:e[+-]?\d+)?", script_code)}
            wrong = not any(round(n, 4) in expected_values for n in literals)
        if wrong:
            issues.append(
                {
                    "type": "numerical_accuracy",
                    "severity": "critical",
                    "message": (
                        "Most plotted values are not in the experiment results. "
                        f"Unknown values: {unknown[:5]}. "
                        f"Use real values such as {vals_list[:3]}"
                    ),
                }
            )

        return issues

    @staticmethod
    def _measured_issues(output_path: str) -> list[dict[str, str]] | None:
        """The checks figure_kit made while the figure was saved; None if there are none."""
        if not output_path:
            return None
        try:
            return list(json.loads(check_file(output_path).read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return None

    # ------------------------------------------------------------------
    # Dimension 2: Text correctness
    # ------------------------------------------------------------------

    def _check_text_correctness(
        self,
        script_code: str,
        fig_info: dict[str, Any],
    ) -> list[dict[str, str]]:
        """Check labels, titles, and legends in the script."""
        issues: list[dict[str, str]] = []

        if not script_code:
            return issues

        # Check for axis labels
        has_xlabel = "set_xlabel" in script_code or "xlabel" in script_code
        has_ylabel = "set_ylabel" in script_code or "ylabel" in script_code

        if not has_xlabel:
            issues.append(
                {
                    "type": "text_correctness",
                    "severity": "warning",
                    "message": "Missing x-axis label",
                }
            )
        if not has_ylabel:
            issues.append(
                {
                    "type": "text_correctness",
                    "severity": "warning",
                    "message": "Missing y-axis label",
                }
            )

        # Check for savefig call
        if "savefig" not in script_code:
            issues.append(
                {
                    "type": "text_correctness",
                    "severity": "critical",
                    "message": "Missing fig.savefig() call — chart will not be saved",
                }
            )

        # Check for plt.close to prevent memory leaks
        if "plt.close" not in script_code and "close()" not in script_code:
            issues.append(
                {
                    "type": "text_correctness",
                    "severity": "warning",
                    "message": "Missing plt.close() — may cause memory leaks",
                }
            )

        return issues

    # ------------------------------------------------------------------
    # Dimension 3: Visual quality (LLM review)
    # ------------------------------------------------------------------

    def _check_visual_quality(
        self,
        script_code: str,
        fig_info: dict[str, Any],
    ) -> list[dict[str, str]]:
        """Ask a model to judge the figure: the image if it can see, else the script."""
        if not script_code:
            return []

        system_prompt = (
            f"{SENIOR_ROLE} Review one figure before it goes to print.\n\n{FIGURE_RULES}\n\n"
            "Judge in this order: is the chart right for the question, does the main finding "
            "stand out, can everything be read at the printed size, is anything misleading.\n"
            "Severity of an issue:\n"
            "- critical: the figure is false, misleading or unreadable\n"
            "- major: it is true but must be drawn again\n"
            "- warning: a matter of taste\n"
            "Report only what you can point to, and say how to fix it.\n\n"
            "Return a JSON object with:\n"
            "- quality_score: 1-10 (8 = a good journal would print it as it is)\n"
            "- issues: list of objects with 'type', 'severity', 'message'\n"
        )
        about = (
            f"Figure: {fig_info.get('title', 'Unknown')}\n"
            f"Caption: {fig_info.get('caption', '')}\n\n"
        )

        result = self._look_at(system_prompt, about, fig_info.get("output_path", ""))
        if result is None:
            result = self._chat_json(
                system_prompt, f"{about}Script:\n```python\n{script_code}\n```", max_tokens=2048
            )

        issues: list[dict[str, str]] = []
        quality_score = result.get("quality_score", 5)

        for issue in result.get("issues", []):
            if isinstance(issue, dict) and issue.get("message"):
                issues.append(
                    {
                        "type": "visual_quality",
                        "severity": issue.get("severity", "warning"),
                        "message": str(issue["message"]),
                    }
                )

        if quality_score < 4:
            issues.append(
                {
                    "type": "visual_quality",
                    "severity": "critical",
                    "message": f"Overall quality score too low: {quality_score}/10",
                }
            )

        return issues

    def _look_at(self, system: str, about: str, output_path: str) -> dict[str, Any] | None:
        """Review of the image itself; None without a vision model or if the call fails."""
        if not (self._vision_model and output_path):
            return None
        from berb.llm.vision import image_message

        try:
            message = image_message(f"{about}The printed figure:", [Path(output_path)])
            with self._stats_lock:
                self._calls += 1
            response = self._llm.chat(
                [message],
                system=system,
                model=self._vision_model,
                max_tokens=2048,
                temperature=0.0,
                json_mode=True,
            )
        except Exception as exc:  # noqa: BLE001 - the script review still stands in
            self.logger.warning("Could not show the figure to %s: %s", self._vision_model, exc)
            return None
        with self._stats_lock:
            self._tokens += getattr(response, "total_tokens", 0)
        return self._parse_json(response.content)

    # ------------------------------------------------------------------
    # Dimension 4: Rendered image validation (pixel-level)
    # ------------------------------------------------------------------

    def _check_rendered_image(self, output_path: str) -> list[dict[str, str]]:
        """Check the rendered PNG for visual defects via pixel analysis.

        Delegates to :func:`berb.experiment.plot_verdict.detect_pixel_defects`,
        which owns this logic so the search-time figure gate and this agent
        cannot drift apart. Detects near-blank images and content clipped at an
        edge; fails open on a missing PIL/numpy or an unreadable file.
        """
        from berb.experiment.plot_verdict import detect_pixel_defects

        return detect_pixel_defects(output_path)
