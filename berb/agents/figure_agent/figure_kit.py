"""Style, standard charts and checks for every figure Berb draws.

Berb copies this file next to the plotting scripts it runs, in the sandbox too, so it
may import nothing from Berb. Matplotlib is imported when first needed, because Berb can
be installed without it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

# Paul Tol's "bright" palette: safe for colour-blind readers.
COLORS = ["#4477AA", "#EE6677", "#228833", "#CCBB44", "#66CCEE", "#AA3377", "#BBBBBB"]
LINE_STYLES = ["-", "--", "-.", ":"]
MARKERS = ["o", "s", "^", "D", "v", "P", "*", "X"]
INK = "#222222"

# Inches on the page. Figures are placed at the size they are drawn, never enlarged.
FIGURE_WIDTH = {"single_column": 3.5, "double_column": 7.0, "full_page": 7.0}
MAX_HEIGHT = 8.5
DPI = 300

LABEL_PT = 8
TICK_PT = 7
MIN_TEXT_PT = 6
MAX_SERIES = 8  # more need small multiples or a colour scale
LOG_RANGE = 100  # positive values that differ by more than this go on a log axis
MANY_POINTS = 2000  # more are stored as an image inside the PDF

DATA_FILE = "figure_data.json"
_RAINBOW = ("jet", "rainbow", "gist_rainbow", "hsv", "nipy_spectral", "gist_ncar", "turbo")


def rc_params(dpi: int = DPI) -> dict[str, Any]:
    return {
        "font.family": "sans-serif",
        "font.sans-serif": ["Arial", "Helvetica", "Liberation Sans", "DejaVu Sans"],
        "mathtext.fontset": "stixsans",
        "font.size": LABEL_PT,
        "axes.labelsize": LABEL_PT,
        "axes.titlesize": LABEL_PT,
        "xtick.labelsize": TICK_PT,
        "ytick.labelsize": TICK_PT,
        "legend.fontsize": TICK_PT,
        "legend.frameon": False,
        "text.color": INK,
        "axes.labelcolor": INK,
        "axes.edgecolor": INK,
        "xtick.color": INK,
        "ytick.color": INK,
        "axes.linewidth": 0.6,
        "xtick.major.width": 0.6,
        "ytick.major.width": 0.6,
        "lines.linewidth": 1.2,
        "lines.markersize": 4,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.axisbelow": True,
        "grid.color": "#DDDDDD",
        "grid.linewidth": 0.5,
        "figure.constrained_layout.use": True,
        "figure.dpi": 100,
        "savefig.dpi": dpi,
        "savefig.bbox": "standard",  # "tight" would change the size on the page
        "pdf.fonttype": 42,  # journals refuse the default Type 3 fonts
    }


def use_style(dpi: int = DPI) -> Any:
    """Apply the style and return ``matplotlib.pyplot``."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from cycler import cycler

    plt.rcParams.update(rc_params(dpi))
    plt.rcParams["axes.prop_cycle"] = cycler(color=COLORS)
    return plt


def data() -> dict[str, Any]:
    """Every measured condition: ``{name: {"metrics": {...}, "ci95_low": ..., ...}}``."""
    return json.loads((Path(__file__).parent / DATA_FILE).read_text(encoding="utf-8"))


# --- standard charts ---------------------------------------------------------


def _needs_log(values: Any) -> bool:
    import numpy as np

    known = np.asarray(values, float)
    known = known[np.isfinite(known)]
    return bool(known.size and known.min() > 0 and known.max() / known.min() > LOG_RANGE)


def _pretty(name: str) -> str:
    return name.replace("_", " ")


def chart_height(n: int) -> float:
    """Inches for a chart with *n* rows."""
    return float(min(MAX_HEIGHT, 0.7 + 0.2 * max(n, 3)))


def comparison(
    names: list[str],
    values: list[float],
    low: list[float],
    high: list[float],
    *,
    quantity: str,
    width: float = FIGURE_WIDTH["single_column"],
) -> Any:
    """One quantity for several conditions: bars from zero, or dots on a log axis."""
    import numpy as np

    plt = use_style()
    rows = list(zip(names, values, low, high, strict=True))
    if not any(re.search(r"\d", name) for name in names):  # numbers give an order of their own
        rows.sort(key=lambda row: -row[1])
    names = [row[0] for row in rows]
    v, lo, hi = np.array([row[1:] for row in rows], float).T
    y = np.arange(len(names))
    log = _needs_log(v)
    if max(map(len, names)) > 22:  # long names would leave no room for the data
        width = max(width, FIGURE_WIDTH["double_column"])

    fig, ax = plt.subplots(figsize=(width, chart_height(len(names))))
    if log:
        ax.set_xscale("log")
        ax.plot(v, y, "o", color=COLORS[0])
        ax.grid(True, axis="x")
    else:
        ax.barh(y, v, height=0.62, color=COLORS[0])
        ax.axvline(0, color=INK, lw=0.6)
    if (hi > lo).any():
        if log:
            lo = np.where(lo > 0, lo, v)
        errors = [np.clip(v - lo, 0, None), np.clip(hi - v, 0, None)]
        ax.errorbar(v, y, xerr=errors, fmt="none", ecolor=INK, elinewidth=0.8, capsize=2)
    if not log and len(names) <= 12:
        for yi, vi, end in zip(
            y, v, np.where(v < 0, np.minimum(v, lo), np.maximum(v, hi)), strict=True
        ):
            ax.annotate(
                f"{vi:.3g}",
                (end, yi),
                xytext=(3 if vi >= 0 else -3, 0),
                textcoords="offset points",
                ha="left" if vi >= 0 else "right",
                va="center",
                fontsize=TICK_PT,
            )
        ax.margins(x=0.15)
    ax.set_yticks(y, [_pretty(n) for n in names])
    ax.tick_params(axis="y", length=0)
    ax.invert_yaxis()
    ax.set_xlabel(quantity)
    return fig


def small_multiples(
    names: list[str],
    metrics: list[str],
    table: list[list[float | None]],
    *,
    width: float = FIGURE_WIDTH["double_column"],
) -> Any:
    """Several quantities for the same conditions, each in a panel with its own scale."""
    import numpy as np
    from matplotlib.ticker import MaxNLocator

    plt = use_style()
    values = np.array(table, float)
    y = np.arange(len(names))
    fig, axes = plt.subplots(
        1, len(metrics), sharey=True, squeeze=False, figsize=(width, chart_height(len(names)))
    )
    for ax, metric, column in zip(axes[0], metrics, values.T, strict=True):
        ax.plot(column, y, "o", color=COLORS[0])
        if _needs_log(column):
            ax.set_xscale("log")
        else:
            ax.xaxis.set_major_locator(MaxNLocator(3))
        ax.grid(True, axis="both")
        ax.tick_params(axis="y", length=0)
        ax.margins(x=0.12)
        ax.set_xlabel(_pretty(metric))
    axes[0][0].set_yticks(y, [_pretty(n) for n in names])
    axes[0][0].invert_yaxis()
    return fig


def heatmap(
    names: list[str],
    metrics: list[str],
    table: list[list[float | None]],
    *,
    width: float = FIGURE_WIDTH["double_column"],
) -> Any:
    """Conditions by quantities. Cells hold the value; colour ranks it within its column."""
    import numpy as np

    plt = use_style()
    values = np.array(table, float)
    shade = np.full(values.shape, np.nan)
    for j, column in enumerate(values.T):
        known = np.isfinite(column)
        if known.any():
            lo, hi = column[known].min(), column[known].max()
            shade[known, j] = (column[known] - lo) / (hi - lo) if hi > lo else 0.5
    fig, ax = plt.subplots(figsize=(width, chart_height(len(names)) + 0.6))
    image = ax.imshow(shade, cmap="cividis", aspect="auto", vmin=0, vmax=1)
    for (i, j), value in np.ndenumerate(values):
        if np.isfinite(value):
            dark = _luminance(image.cmap(shade[i, j])) < 0.45
            color = "white" if dark else INK
            ax.text(j, i, f"{value:.3g}", ha="center", va="center", color=color, fontsize=TICK_PT)
    ax.set_xticks(range(len(metrics)), [_pretty(m) for m in metrics], rotation=30, ha="right")
    ax.set_yticks(range(len(names)), [_pretty(n) for n in names])
    ax.tick_params(length=0)
    ax.spines[:].set_visible(False)
    bar = fig.colorbar(image, ax=ax, shrink=0.8, ticks=[0, 1])
    bar.ax.set_yticklabels(["lowest", "highest"])
    bar.set_label("value within its column")
    bar.outline.set_visible(False)
    return fig


# --- checks ------------------------------------------------------------------


def _luminance(color: Any) -> float:
    from matplotlib.colors import to_rgb

    r, g, b = to_rgb(color)
    return 0.299 * r + 0.587 * g + 0.114 * b


def _is_number(text: str) -> bool:
    plain = re.sub(r"\\(mathdefault|times|cdot|mathrm|mathregular|pi)", "", text)
    return bool(re.search(r"\d", plain) and re.fullmatch(r"[\d\s.,+\-−–×*/^%$(){}eEπ\\]+", plain))


def _overlap(a: Any, b: Any) -> bool:
    """True if two boxes share more than a hair's breadth."""
    return bool(min(a.x1, b.x1) - max(a.x0, b.x0) > 1 and min(a.y1, b.y1) - max(a.y0, b.y0) > 1)


def _tick_labels(axis: Any) -> list[Any]:
    """The tick labels of *axis* that are drawn."""
    lo, hi = sorted(axis.get_view_interval())
    slack = (hi - lo) * 1e-9
    places = [*axis.get_majorticklocs(), *axis.get_minorticklocs()]
    labels = [*axis.get_majorticklabels(), *axis.get_minorticklabels()]
    return [
        label
        for place, label in zip(places, labels, strict=False)
        if lo - slack <= place <= hi + slack and label.get_visible() and label.get_text().strip()
    ]


def check(fig: Any, *, cropped: bool = False) -> list[dict[str, str]]:
    """What a strict referee would send back, measured on the drawn figure.

    ``critical`` misleads the reader; ``major`` needs a new drawing but is still true.
    """
    import numpy as np
    from matplotlib.container import BarContainer
    from matplotlib.patches import Wedge
    from matplotlib.text import Text

    found: dict[str, str] = {}
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()

    def box(text: Any) -> Any:
        return text.get_window_extent(renderer)

    if fig.get_figwidth() > FIGURE_WIDTH["full_page"] + 0.1 or fig.get_figheight() > 9.5:
        found[
            "The figure is larger than the page and its text shrinks. Draw it 3.5 or 7 in wide."
        ] = "major"

    shown: list[Any] = []
    for ax in fig.axes:
        if not ax.get_visible():
            continue
        for name, axis, common in (
            ("x", ax.xaxis, getattr(fig, "_supxlabel", None)),
            ("y", ax.yaxis, getattr(fig, "_supylabel", None)),
        ):
            labels = _tick_labels(axis) if ax.axison and axis.get_visible() else []
            shown += labels
            numeric = [t for t in labels if _is_number(t.get_text())]
            if numeric and not axis.label.get_text().strip() and common is None:
                found[f"A numeric {name}-axis has no label. Name the quantity and its unit."] = (
                    "major"
                )
            upright = [t for t in labels if t.get_rotation() % 90 == 0]
            boxes = [box(t) for t in upright]
            if any(_overlap(a, b) for a, b in zip(boxes, boxes[1:], strict=False)):
                found[f"Tick labels on a {name}-axis overlap."] = "major"

        drawn = [
            *ax.images,
            *ax.patches,
            *ax.texts,
            *(c for c in ax.collections if len(c.get_offsets()) or len(c.get_paths())),
            *(n for n in ax.get_lines() if np.isfinite(np.asarray(n.get_ydata(), float)).any()),
        ]
        if ax.axison and not drawn:
            found["A panel shows no data."] = "critical"

        for bars in (c for c in ax.containers if isinstance(c, BarContainer) and len(c)):
            upright_bars = getattr(bars, "orientation", "vertical") != "horizontal"
            axis = ax.yaxis if upright_bars else ax.xaxis
            log = axis.get_scale() == "log"
            lo, hi = sorted(axis.get_view_interval())
            edges = sorted(
                (p.get_x(), p.get_x() + p.get_width())
                if upright_bars
                else (p.get_y(), p.get_y() + p.get_height())
                for p in bars
            )
            histogram = len(edges) > 4 and all(
                abs(b[0] - a[1]) < 1e-6 * max(abs(b[1]), 1e-12) + 0.01 * (a[1] - a[0])
                for a, b in zip(edges, edges[1:], strict=False)
            )
            if log and not histogram:
                found["Bars on a log axis have no true length. Use dots with intervals."] = (
                    "critical"
                )
            elif not log and not lo <= 0 <= hi:
                found["The bars do not start at zero. Start at zero or use dots."] = "critical"

        if any(isinstance(p, Wedge) for p in ax.patches):
            found["Pie slices are hard to compare. Use bars or dots."] = "major"
        if any(type(c).__name__ == "Poly3DCollection" for c in ax.collections) and not any(
            c.get_array() is not None for c in ax.collections
        ):
            found["3D bars or faces distort the values. Use a 2D chart."] = "major"

        mapped = [*ax.images, *(c for c in ax.collections if c.get_array() is not None)]
        if any(m.get_cmap().name.removesuffix("_r") in _RAINBOW for m in mapped):
            found[
                "A rainbow colour map shows steps that are not in the data. Use viridis, "
                "cividis, or twilight for angles."
            ] = "major"

        series = [
            line
            for line in ax.get_lines()
            if line.get_visible() and not str(line.get_label()).startswith("_")
        ]
        if len(series) > MAX_SERIES:
            found[f"More than {MAX_SERIES} named lines in one panel. Use small multiples."] = (
                "major"
            )
        for i, a in enumerate(series):
            for b in series[i + 1 :]:
                same = (a.get_linestyle(), a.get_marker()) == (b.get_linestyle(), b.get_marker())
                if same and abs(_luminance(a.get_color()) - _luminance(b.get_color())) < 0.08:
                    found[
                        "Two lines differ only in hue. Give them other markers or line "
                        "styles, or label them directly."
                    ] = "major"

        notes = [t for t in ax.texts if t.get_visible() and t.get_text().strip()]
        plain = [box(t) for t in notes[:300] if t.get_rotation() % 90 == 0]
        if any(_overlap(a, b) for i, a in enumerate(plain) for b in plain[i + 1 :]):
            found["Text inside a panel overlaps other text."] = "major"
        shown += [*notes, ax.xaxis.label, ax.yaxis.label, ax.title]
        for legend in [ax.get_legend()]:
            if legend is not None:
                shown += legend.get_texts()
    shown += [t for t in fig.texts if isinstance(t, Text)]

    shown = [t for t in shown if t.get_visible() and t.get_text().strip()]
    if any(t.get_fontsize() < MIN_TEXT_PT for t in shown):
        found[f"Some text is smaller than {MIN_TEXT_PT} pt."] = "major"
    page = fig.bbox
    if not cropped and any(
        b.x0 < page.x0 - 1 or b.y0 < page.y0 - 1 or b.x1 > page.x1 + 1 or b.y1 > page.y1 + 1
        for b in map(box, shown)
        if np.isfinite([b.x0, b.y0, b.x1, b.y1]).all()
    ):
        found["Some text is cut off at the edge of the figure."] = "major"

    return [
        {"type": "design", "severity": severity, "message": message}
        for message, severity in found.items()
    ]


# --- saving ------------------------------------------------------------------


def check_file(image: str | Path) -> Path:
    return Path(image).with_suffix(".check.json")


def _save_vector(fig: Any, path: Path, savefig: Any, **options: Any) -> None:
    """Write the PDF that the paper uses. Dense points go in as an image, text never does."""
    for ax in fig.axes:
        for artist in [*ax.collections, *ax.get_lines()]:
            points = artist.get_offsets() if hasattr(artist, "get_offsets") else artist.get_xdata()
            if len(points) > MANY_POINTS:
                artist.set_rasterized(True)
    options = {**options, "dpi": 2 * DPI}
    options.pop("format", None)
    savefig(fig, path.with_suffix(".pdf"), **options)


def save(fig: Any, path: str | Path) -> Path:
    """Save *fig* as PNG and PDF, and close it."""
    import matplotlib.pyplot as plt
    from matplotlib.figure import Figure

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _save_vector(fig, path, Figure.savefig)
    fig.savefig(path)
    plt.close(fig)
    return path


def install() -> None:
    """From now on each PNG a script saves gets a PDF and a file of check results beside it."""
    import matplotlib

    matplotlib.use("Agg")
    matplotlib.rcParams["pdf.fonttype"] = 42
    from matplotlib.figure import Figure

    original = Figure.savefig

    def savefig(self: Any, fname: Any, **options: Any) -> None:
        if isinstance(fname, str | Path) and Path(fname).suffix.lower() == ".png":
            path = Path(fname)
            crop = options.get("bbox_inches", matplotlib.rcParams["savefig.bbox"])
            issues = check(self, cropped=crop == "tight")
            check_file(path).write_text(json.dumps(issues, indent=2), encoding="utf-8")
            _save_vector(self, path, original, **options)
        original(self, fname, **options)

    Figure.savefig = savefig  # type: ignore[method-assign]
