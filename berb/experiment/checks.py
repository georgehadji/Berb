"""Checks that are fixed in the plan before the experiment and decided by code after it.

A check names a quantity the program prints, and the limit it must keep. It says how far the
results can be trusted, and never changes the verdict on a hypothesis.
"""

from __future__ import annotations

import math
import operator
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

CHECK_PREFIX = "check:"

_NAME = re.compile(r"[a-z][a-z0-9_]{2,59}")
_LINE = re.compile(rf"^\s*{CHECK_PREFIX}\s*([a-z][a-z0-9_]*)\s*=\s*(\S+)", re.MULTILINE)
_COMPARATORS: dict[str, tuple[str, Callable[[float, float], bool]]] = {
    "lt": ("<", operator.lt),
    "lte": ("<=", operator.le),
    "gt": (">", operator.gt),
    "gte": (">=", operator.ge),
}


class CheckStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    NOT_MEASURED = "not_measured"


class Purpose(StrEnum):
    FAILURE = "failure"
    """Something in the design could make the conclusion wrong."""

    RIVAL = "rival"
    """Another explanation would give the same result."""


@dataclass(frozen=True)
class Threshold:
    """A machine-checkable limit on a measured quantity."""

    metric_key: str
    """The quantity this threshold applies to."""

    comparator: str = "lt"
    """Comparison operator: 'lt', 'lte', 'gt' or 'gte'."""

    value: float = 0.0
    """The value to compare against."""

    def holds(self, measured: float) -> bool:
        return _COMPARATORS[self.comparator][1](measured, self.value)

    def __str__(self) -> str:
        return f"{_COMPARATORS[self.comparator][0]} {self.value:g}"


@dataclass(frozen=True)
class Check:
    name: str
    limit: Threshold
    """What must hold for the check to pass."""

    purpose: Purpose
    meaning: str
    """What is true if the check fails."""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "purpose": self.purpose.value,
            "quantity": self.limit.metric_key,
            "comparator": self.limit.comparator,
            "limit": self.limit.value,
            "meaning": self.meaning,
        }


@dataclass(frozen=True)
class CheckResult:
    check: Check
    status: CheckStatus
    value: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {**self.check.to_dict(), "value": self.value, "status": self.status.value}


def _text(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def read_check(raw: Mapping[str, Any], purpose: Purpose | None = None) -> Check | None:
    """The check that *raw* describes, or None if code could not decide it."""
    name, quantity, meaning = (_text(raw.get(key)) for key in ("name", "quantity", "meaning"))
    comparator, limit = _text(raw.get("comparator")), raw.get("limit")
    if not _NAME.fullmatch(name) or not quantity or not meaning or comparator not in _COMPARATORS:
        return None
    if isinstance(limit, bool) or not isinstance(limit, (int, float)) or not math.isfinite(limit):
        return None
    try:
        purpose = purpose or Purpose(str(raw.get("purpose")))
    except ValueError:
        return None
    return Check(name, Threshold(quantity, comparator, float(limit)), purpose, meaning)


def planned_checks(plan: object) -> tuple[Check, ...]:
    """The checks in an experiment plan."""
    entries = plan.get("checks") if isinstance(plan, dict) else None
    if not isinstance(entries, list):
        return ()
    found = (read_check(entry) for entry in entries if isinstance(entry, dict))
    return tuple(check for check in found if check is not None)


def read_values(stdout: str) -> dict[str, list[float]]:
    """The values on the ``check: <name> = <value>`` lines of a run; NaN if it is no number."""
    values: dict[str, list[float]] = {}
    for name, text in _LINE.findall(stdout):
        try:
            value = float(text)
        except ValueError:
            value = math.nan
        values.setdefault(name, []).append(value)
    return values


def evaluate(
    checks: Sequence[Check], values: Mapping[str, Sequence[float]]
) -> tuple[CheckResult, ...]:
    """Compare each check with what the run printed. If it printed several values, all must hold."""

    def result(check: Check) -> CheckResult:
        measured = values.get(check.name, ())
        if not measured or not all(map(math.isfinite, measured)):
            return CheckResult(check, CheckStatus.NOT_MEASURED)
        broken = [v for v in measured if not check.limit.holds(v)]
        status = CheckStatus.FAILED if broken else CheckStatus.PASSED
        return CheckResult(check, status, (broken or measured)[0])

    return tuple(map(result, checks))


def checks_block(summary: object) -> str:
    """Prompt section with the check results that ``experiment_summary.json`` keeps."""
    entries = summary.get("checks") if isinstance(summary, dict) else None
    if not entries:
        return ""
    lines = []
    for entry in entries:
        check = read_check(entry)
        if check is None:
            continue
        measured = "" if entry.get("value") is None else f"{entry['value']:g}, "
        lines.append(
            f"- {entry['status'].replace('_', ' ').upper()} {check.name} ({check.purpose.value}): "
            f"{check.limit.metric_key}: {measured}required {check.limit}. "
            f"A failure means: {check.meaning}\n"
        )
    return (
        "\n\n## Checks Fixed Before the Experiment\n"
        "Code compared each value with its limit. The checks change no verdict; they say how far "
        "the results can be trusted. A failed check is a reason to refine the experiment. Name "
        "every failed or not measured check in the limitations; a rival explanation whose check "
        "did not pass is not excluded.\n" + "".join(lines)
    )
