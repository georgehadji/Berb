"""Headline check: percentage changes in the abstract must follow from the paper's tables.

Deterministic, no LLM. A claim such as "reduced ECE by 36.7%" is supported if
some pair of values in one table column or row differs by that much, within the
rounding of the printed numbers.
"""

from __future__ import annotations

import re
from itertools import groupby, permutations
from typing import Final

_RE_ABSTRACT: Final = re.compile(
    r"^[#*\s]*abstract\b[*:.\s]*(.*?)(?=^#+\s|\Z)", re.IGNORECASE | re.MULTILINE | re.DOTALL
)
_NUM: Final = r"(\d+(?:\.\d+)?)"
_RE_CHANGE: Final = re.compile(
    r"\b(?:reduc|improv|decreas|increas|lower|rais|cut|drop|gain|boost|outperform|exceed)\w*"
    r"(?:[^.;%]|\.\d){0,100}?\bby\s+(?:up to |approximately |about |roughly |~)*"
    + _NUM
    + r"\s*\\?%"
    r"|" + _NUM + r"\s*\\?%\s+(?:relative\s+)?"
    r"(?:reduction|improvement|decrease|increase|gain|drop|lower|higher)\b",
    re.IGNORECASE,
)
# Percentage points of uncertainty tolerated from the rounding of table values.
_MAX_ROUNDING: Final = 3.0
_RE_DOWN: Final = re.compile(r"\b(?:reduc|decreas|lower|cut|drop)", re.IGNORECASE)
_RE_UP: Final = re.compile(r"\b(?:increas|rais|gain|boost|higher)", re.IGNORECASE)
_RE_NUMBER: Final = re.compile(r"-?\d+(?:\.\d+)?")


def _unit(token: str) -> float:
    """Size of the last printed digit: 0.01 for "0.95"."""
    return 10.0 ** -len(token.partition(".")[2])


def _table_series(text: str) -> list[list[tuple[float, float]]]:
    """(value, rounding error) lists, one per table column and per table row.

    The n-th number of each cell forms its own series, so ``mean ± std`` cells
    give one series of means and one of deviations.
    """
    series: dict[tuple[int, str, int, int], list[tuple[float, float]]] = {}
    lines = [ln.strip() for ln in text.splitlines()]
    blocks = [list(g) for is_row, g in groupby(lines, lambda ln: ln.startswith("|")) if is_row]
    for table, rows in enumerate(blocks):
        for r, row in enumerate(rows):
            for c, cell in enumerate(row.strip("|").split("|")):
                for n, tok in enumerate(_RE_NUMBER.findall(cell)):
                    value = (float(tok), _unit(tok) / 2)
                    series.setdefault((table, "col", c, n), []).append(value)
                    series.setdefault((table, "row", r, n), []).append(value)
    return list(series.values())


def _explains(old: tuple[float, float], new: tuple[float, float], pct: float, tol: float) -> bool:
    """True if going from *old* to *new* is a change of *pct* percent (or percentage points)."""
    (a, da), (b, db) = (abs(old[0]), old[1]), (abs(new[0]), new[1])
    # Fractions (0.95) count in points as percentages (95) do.
    scale = 100.0 if a <= 1 and b <= 1 else 1.0
    candidates = [(abs(b - a) * scale, (da + db) * scale)]
    if a > 0:
        candidates.append((abs(b - a) / a * 100, (da * b / a + db) / a * 100))
    # A pair printed too coarsely to pin the change down supports nothing.
    return any(err <= _MAX_ROUNDING and abs(v - pct) <= tol + err for v, err in candidates)


def unsupported_headline_changes(paper: str) -> list[str]:
    """Percentage-change claims in the abstract that no table of *paper* supports.

    Empty if the paper has no abstract or no numeric table to check against.
    """
    abstract = _RE_ABSTRACT.search(paper)
    series = _table_series(paper)
    if abstract is None or not series:
        return []
    unsupported = []
    for m in _RE_CHANGE.finditer(abstract.group(1)):
        phrase = " ".join(m.group(0).split())
        # shortcut: averages over several rows are not recomputed, add if they prove common
        if re.search(r"\b(?:average|mean)\b", phrase, re.IGNORECASE):
            continue
        token = m.group(1) or m.group(2)
        pct, tol = float(token), _unit(token)
        # "improved" has no direction: ECE improves downwards, accuracy upwards.
        down, up = _RE_DOWN.search(phrase), _RE_UP.search(phrase)
        if not any(
            _explains(a, b, pct, tol)
            for s in series
            for a, b in permutations(s, 2)
            if not (down and not up and b[0] > a[0]) and not (up and not down and b[0] < a[0])
        ):
            unsupported.append(phrase)
    return unsupported
