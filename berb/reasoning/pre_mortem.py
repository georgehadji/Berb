"""Pre-mortem of an experiment plan: why could its conclusion be wrong?

The method is prospective hindsight (Klein 1989, 2007): assume the failure, then ask for its
causes. A model proposes the risks; code keeps only those a run can measure.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from berb.experiment.checks import Check, Purpose, read_check
from berb.utils.model_json import ask_json, read_entries
from berb.utils.sanitize import wrap_untrusted

logger = logging.getLogger(__name__)

Ask = Callable[[str], str]

_MOST: dict[Purpose, int] = {Purpose.FAILURE: 4, Purpose.RIVAL: 2}

_QUESTIONS: dict[Purpose, str] = {
    Purpose.FAILURE: """The study below is finished, and its conclusion turned out to be wrong.
Why? Look for causes in this design, not for general ones. Usual causes in numerical dynamics are
the step size, the maximum time, the precision of chaotic orbits, the choice of start points or of
the crossing line, cases that are not independent, a prediction rule that fails in a limit where
the answer is known, and a missing case of weak forcing.""",
    Purpose.RIVAL: """The study below is finished, and its data support the hypotheses. Another
explanation would have given the same data. Which one, and which measurement in this experiment
separates the two?""",
}

_RISKS = """{question}

{plan}

{hypotheses}

Give at most {most}, the most likely first, and none that the plan already rules out. Each needs a
check: one number that the program of this experiment can compute and print, and the limit that the
number keeps if the worry is unfounded. The limit is fixed now, before any result is known. Leave
out a worry that no number can settle.

Reply with JSON only:
{{"risks": [{{"name": "lower_case_with_underscores",
  "quantity": "what is computed, from which cases, and in which unit",
  "comparator": "lt, lte, gt or gte", "limit": 0.05,
  "meaning": "what is true if the number breaks the limit"}}]}}"""

_REVISION = """This is the plan of an experiment, and checks that someone else fixed for it.

{plan}

CHECKS:
{checks}

Revise the plan once, so that the experiment measures the quantity of every check. Change an entry
or exchange a control for a better one before you add one: there may be at most {entries} entries
in baselines, proposed_methods and ablations together, and the experiment has no more time than
before. Keep the hypotheses, the rules that decide them and everything that needs no change.

Reply with the whole plan as one JSON object with the same keys: {keys}."""

_SECTIONS = ("baselines", "proposed_methods", "ablations")


def find_risks(plan: str, hypotheses: str, *, ask: Ask) -> tuple[Check, ...] | None:
    """Checks for what could make the conclusion wrong, or None if the model gave no answer."""
    found: dict[str, Check] = {}
    answered = False
    for purpose, question in _QUESTIONS.items():
        reply = ask_json(
            ask,
            _RISKS.format(
                question=question,
                plan=wrap_untrusted(plan, "experiment plan"),
                hypotheses=wrap_untrusted(hypotheses, "hypotheses"),
                most=_MOST[purpose],
            ),
        )
        answered = answered or "risks" in reply
        proposed = [read_check(entry, purpose) for entry in read_entries(reply, "risks")]
        usable = [check for check in proposed if check is not None and check.name not in found]
        if len(usable) < len(proposed):
            logger.info("Dropped %d risk(s) without a usable check", len(proposed) - len(usable))
        found.update({check.name: check for check in usable[: _MOST[purpose]]})
    return tuple(found.values()) if answered else None


def revise_plan(plan: dict[str, Any], checks: tuple[Check, ...], *, ask: Ask) -> dict[str, Any]:
    """*plan* with the checks, changed by the model so that the experiment can measure them.

    The checks and the objectives, which hold the rules for the hypotheses, are never the
    model's: whoever revises the plan does not choose what it is judged by.
    """
    listed = [check.to_dict() for check in checks]
    reply = ask_json(
        ask,
        _REVISION.format(
            plan=json.dumps(plan, indent=1, ensure_ascii=False, default=str),
            checks=json.dumps(listed, indent=1, ensure_ascii=False),
            entries=sum(len(plan.get(section) or ()) for section in _SECTIONS),
            keys=", ".join(plan),
        ),
    )
    complete = all(type(reply.get(key)) is type(value) for key, value in plan.items() if value)
    if not complete:
        logger.warning("The revised plan is incomplete; the plan keeps its form")
    revised = {key: reply[key] for key in plan if key in reply} if complete else {}
    kept = {"objectives": plan["objectives"]} if "objectives" in plan else {}
    return {**plan, **revised, **kept, "checks": listed}
