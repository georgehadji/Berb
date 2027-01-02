"""Decide a comment from the evidence, by someone who is not told what the paper says.

Numbers are computed here. Everything else is a question with two possible answers, A and B, to a
model that did not raise the comment; its answer counts only with a quote found in the evidence.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable, Mapping

from berb.integrity.anchors import quote_in_text
from berb.review.objections import Answer, Measurement, Objection, Side, Status, settle
from berb.review.panel import Ask
from berb.utils.model_json import ask_json
from berb.utils.sanitize import wrap_untrusted

Values = Mapping[str, Mapping[str, float]]
"""Condition to quantity to measured value."""

_STATED = re.compile(
    r"(?P<sign>[-\u2212]?)(?P<digits>\d+(?:,\d{3})*(?:\.\d+)?)"
    r"(?:e(?P<e>[-+]?\d+)|\s*(?:\u00d7|x|\\times)\s*10\^?\{?(?P<ten>[-\u2212]?\d+)\}?)?",
    re.IGNORECASE,
)

# The evidence comes first: providers charge less for a beginning they have seen before.
_PROMPT = """{evidence}

Answer one question about a numerical study from the evidence above, and from nothing else. Two
answers have been proposed. Choose the one that the evidence shows to be right. Choose "neither" if
it shows neither, or if the evidence does not settle the question.

QUESTION: {question}

A: {a}
B: {b}

Reply with JSON only:
{{"answer": "A, B or neither", "quote": "the words or lines of the evidence that decide it, copied
exactly, at least 20 characters"}}"""


def _paper_first(objection: Objection) -> bool:
    """Whether A is the paper's answer: fixed by the id, so that the order says nothing."""
    return int(objection.id, 16) % 2 == 0


def ask_blind(objection: Objection, evidence: str, ask: Ask, *, by: str) -> Answer | None:
    """The side that a model chooses, or None if it gave no usable answer."""
    sides = (Side.PAPER, Side.COMMENT) if _paper_first(objection) else (Side.COMMENT, Side.PAPER)
    texts = {Side.PAPER: objection.if_paper_right, Side.COMMENT: objection.if_comment_right}
    prompt = _PROMPT.format(
        question=objection.question,
        a=texts[sides[0]],
        b=texts[sides[1]],
        evidence=wrap_untrusted(evidence, "evidence"),
    )
    reply = ask_json(lambda text: ask(text).text, prompt)
    choice = {"a": sides[0], "b": sides[1], "neither": Side.NEITHER}.get(
        str(reply.get("answer")).strip(" .").lower()
    )
    if choice is None:
        return None
    quote = reply.get("quote")
    quote = quote.strip() if isinstance(quote, str) else ""
    # The disputed words prove nothing about themselves, should they stand in the evidence.
    verified = quote_in_text(quote, evidence) and not quote_in_text(quote, objection.passage)
    return Answer(choice, quote, by, verified)


def _read_number(text: str) -> tuple[float, float] | None:
    """A number as the paper writes it, and half a unit of its last digit."""
    found = _STATED.search(text)
    if found is None:
        return None
    digits = found["digits"].replace(",", "")
    scale = 10.0 ** int((found["e"] or found["ten"] or "0").replace("\u2212", "-"))
    decimals = len(digits.partition(".")[2])
    value = float(digits) * scale * (-1 if found["sign"] else 1)
    return value, 0.5 * 10.0**-decimals * scale


def _compute(operation: str, a: float, b: float) -> float | None:
    if operation == "difference":
        return a - b
    if b == 0:
        return None
    return {"ratio": a / b, "percent": 100 * (a - b) / b}.get(operation)


def _candidates(m: Measurement, values: Values) -> Iterable[float]:
    """What the number could be if the reviewer named the wrong cases of the same quantity."""
    measured = {c: v[m.quantity] for c, v in values.items() if m.quantity in v}
    if m.operation == "value":
        yield from measured.values()
        return
    for a, first in measured.items():
        for b, second in measured.items():
            if a != b and {a, b} & set(m.conditions):
                result = _compute(m.operation, first, second)
                if result is not None:
                    yield result


def check_number(objection: Objection, values: Values) -> Answer | None:
    """Compare the number in the passage with the measured values, or None if code cannot.

    A number that fits other cases of the same quantity is not called wrong: the reviewer may
    have named the wrong ones.
    """
    m = objection.measurement
    stated = _read_number(m.stated) if m is not None else None
    if m is None or stated is None:
        return None
    try:
        measured = [values[c][m.quantity] for c in m.conditions]
    except KeyError:
        return None
    if m.operation == "value" and len(measured) == 1:
        actual: float | None = measured[0]
    elif m.operation != "value" and len(measured) == 2:
        actual = _compute(m.operation, *measured)
    else:
        return None
    if actual is None or not math.isfinite(actual):
        return None
    value, rounding = stated

    def fits(number: float) -> bool:
        # The text may give the size of a change and its direction in words.
        unsigned = m.operation in ("difference", "percent")
        off = abs(abs(number) - abs(value)) if unsigned else abs(number - value)
        return off <= rounding * (1 + 1e-6) + 1e-12 * abs(number)

    shown = f"{m.operation} of {m.quantity} for {', '.join(m.conditions)} = {actual:.6g}"
    if fits(actual):
        return Answer(Side.PAPER, shown, "code", verified=True)
    if any(map(fits, _candidates(m, values))):
        return None
    return Answer(Side.COMMENT, shown, "code", verified=True)


Check = Callable[[Objection], Answer | None]


def decide(objection: Objection, checks: Iterable[Check]) -> tuple[Objection, list[Answer]]:
    """Ask one after the other until the comment is decided, and keep every answer.

    There is no vote: the first answer that code could verify decides.
    """
    answers: list[Answer] = []
    for check in checks:
        answer = check(objection)
        if answer is not None:
            answers.append(answer)
        objection = settle(objection, answer)
        if objection.status is not Status.UNDECIDED:
            break
    return objection, answers
