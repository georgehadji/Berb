"""Design rules for the figures in Berb's papers.

``figure_kit`` owns the look and the checks that can be measured; this module owns what
the models are told. The rules follow three public guides, in our own words:

- https://www.getclaudeskills.com/skills/data-visualization-langchain-ai
- https://github.com/NTCoding/claude-skillz/blob/main/data-visualization/SKILL.md
- https://www.claudecodehq.com/blog/claude-dataviz-skills

Where they differ from journal practice the journal wins: the finding goes in the caption
and not in a title on the figure, and the paper gets vector graphics.
"""

from __future__ import annotations

from typing import Any

from berb.agents.figure_agent.figure_kit import (
    DPI,
    FIGURE_WIDTH,
    LABEL_PT,
    LOG_RANGE,
    MAX_SERIES,
    MIN_TEXT_PT,
    TICK_PT,
)

# ---------------------------------------------------------------------------
# What the models are told
# ---------------------------------------------------------------------------

SENIOR_ROLE = (
    "You are a senior scientific data visualizer. You plan, draw and judge figures for "
    "peer-reviewed journals, and you would rather leave a figure out than print one that "
    "misleads or says nothing."
)

CAPTION_RULE = (
    "The first sentence of a caption states the finding. Then say what is plotted, what the "
    "symbols, bands and error bars mean, and how many runs or samples stand behind a point."
)

FIGURE_RULES = f"""\
DESIGN RULES
1. One question per figure. Decide the one comparison the reader must see; it sets the chart:
   amounts of a few conditions -> bars or dots; change along a parameter or time -> lines;
   relation of two quantities -> scatter; prediction against measurement -> scatter with the
   identity line and equal axes; spread -> histogram or box plot with the points;
   a quantity over two parameters -> heatmap with a labelled colour bar.
   One or two numbers belong in the text, not in a figure.
2. Show the comparison by position on a common scale first, then by length. Angle, area and
   colour are read badly: no pie, radar or 3D bar charts.
3. Bars start at zero and never stand on a log axis. Otherwise use dots with intervals.
   Positive values that span more than a factor of {LOG_RANGE} go on a log axis.
4. Quantities with different units never share an axis, and there is no second y-axis. Use
   panels side by side with a common axis, tagged (a), (b), ...
5. Show the uncertainty wherever the data has it.
6. Colours come from COLORS, and a thing keeps its colour in every figure. Colour is never the
   only difference: add a marker, a line style or a direct label. At most {MAX_SERIES} series in a
   panel. Magnitude -> viridis or cividis; a real midpoint -> RdBu; angles -> twilight; never jet.
7. Label axes with quantity, symbol and unit, in words a reader knows, not code names. Label
   series directly if there is room; otherwise use a legend that covers no data.
8. Thousands of points: small and transparent markers, or a density.
9. Draw only what informs: no title, caption or description inside the figure, no shadows, no
   frames, faint grid at most. Mark the main finding with at most two short notes or a
   reference line.
10. Draw at the printed size, {FIGURE_WIDTH["single_column"]} or {FIGURE_WIDTH["double_column"]} in wide, labels {LABEL_PT} pt, ticks {TICK_PT} pt, nothing below
   {MIN_TEXT_PT} pt.
11. Plot only measured values. Leave a missing value out and never draw it as zero."""

# ---------------------------------------------------------------------------
# Charts
# ---------------------------------------------------------------------------

CHART_TYPES = (
    "bar_comparison",
    "grouped_bar",
    "training_curve",
    "loss_curve",
    "heatmap",
    "confusion_matrix",
    "scatter_plot",
    "violin_box",
    "ablation_grouped",
    "line_multi",
)
MAX_BARS = 30  # more cannot be read
DEFAULT_FIGURE_HEIGHT = 2.8


def get_style_preamble(*, dpi: int = DPI) -> str:
    """The lines every plotting script starts with."""
    return f"""\
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import figure_kit
from figure_kit import COLORS, LINE_STYLES, MARKERS

figure_kit.use_style(dpi={dpi})"""


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------

# Metrics that describe the run, not its result. Plain "time" is not among them: the
# median crossing time of an orbit is a result.
_RUN_METRICS = {
    "time_budget_sec",
    "execution_time",
    "total_time",
    "timeout",
    "success_rate",
    "num_conditions",
    "total_conditions",
    "calibration_iterations",
}
_RUN_TERMS = ("elapsed", "runtime", "run_time", "wall_time", "walltime", "seed")


def is_result_metric(name: str) -> bool:
    """False for timings and seeds of the run, which say nothing about the result."""
    low = name.lower()
    base = low.removesuffix("_mean").removesuffix("_std")
    return base not in _RUN_METRICS and not any(term in low for term in _RUN_TERMS)


def metric_value(metrics: dict[str, Any], key: str) -> float | None:
    """The mean of *key*, or its single value; None if it was not measured."""
    for name in (f"{key}_mean", key):
        try:
            return float(metrics[name])
        except (KeyError, TypeError, ValueError):
            continue
    return None
