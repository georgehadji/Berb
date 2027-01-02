"""Challenge of a doubtful decision at stage 15: one exchange, then a third model decides.

Code finds the doubt from what the run printed, so a clear decision costs nothing. The challenger,
the defender and the judge come from three vendors, and a side wins only with a quote that code
finds in the evidence. Anything less leaves the decision as it was.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from berb.experiment.checks import CheckStatus
from berb.integrity.anchors import quote_in_text
from berb.llm.cross_model import provider_family
from berb.review.panel import Ask
from berb.utils.model_json import ask_json
from berb.utils.sanitize import wrap_untrusted

_VERDICT = "verdict:"
_HYPOTHESIS = re.compile(r"\bH\d+\b")

# The evidence comes first: providers charge less for a beginning they have seen before.
_TASK = """{evidence}

The above is what a numerical study found. Its authors now choose: PROCEED (write the paper),
REFINE (repair or enlarge the experiment and run it again) or PIVOT (ask another question). A
refuted hypothesis is a result and a reason to proceed.

"""

_CHALLENGE = (
    _TASK
    + """They chose {decision}. Code sees a reason to doubt that: {reason}. Make the
strongest honest case for {alternative}, from the evidence only. If there is none, leave
"argument" empty.

Reply with JSON only: {{"argument": "at most 150 words", "quote": "words or lines of
the evidence that prove it, copied exactly, at least 20 characters"}}"""
)

_DEFENCE = (
    _TASK
    + """You chose {decision}. A reviewer argues for {alternative}:

{argument}

Answer once, from the evidence only. If the reviewer is right, say so.

Reply with JSON only: {{"argument": "at most 150 words"}}"""
)

_JUDGEMENT = (
    _TASK
    + """Two colleagues disagree. Decide from the evidence, not from who argues better.

A, for {a}:
{argument_a}

B, for {b}:
{argument_b}

Choose "neither" if the evidence does not settle it.

Reply with JSON only: {{"answer": "A, B or neither", "quote": "words or lines of
the evidence that decide it, copied exactly, at least 20 characters"}}"""
)


@dataclass(frozen=True)
class Doubt:
    reason: str
    alternative: str
    """The decision to argue for."""


@dataclass(frozen=True)
class Challenge:
    """What was said, and the decision that stands after it."""

    before: str
    after: str
    doubt: Doubt
    outcome: str
    """Why the decision changed or stayed."""

    challenge: str = ""
    defence: str = ""
    quote: str = ""
    """What decided it, in the words of the evidence."""

    models: tuple[str, ...] = ()
    """Challenger, defender and judge, as far as they answered."""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def find_doubt(decision: str, hypotheses: str, summary: object) -> Doubt | None:
    """A conflict between *decision* and what code knows of the run, or None.

    *summary* is the content of ``experiment_summary.json``.
    """
    if not isinstance(summary, Mapping):
        return None
    checks = [c for c in summary.get("checks") or () if isinstance(c, Mapping)]
    failed = [str(c.get("name")) for c in checks if c.get("status") == CheckStatus.FAILED]
    if decision == "proceed":
        if not failed:
            return None
        return Doubt(f"checks fixed before the experiment failed: {', '.join(failed)}", "refine")
    lines = [str(s) for s in summary.get("statements") or () if str(s).startswith(_VERDICT)]
    return (
        Doubt("every hypothesis has its verdict", "proceed")
        if _all_decided(hypotheses, lines)
        else None
    )


def _all_decided(hypotheses: str, verdicts: Sequence[str]) -> bool:
    wanted = set(_HYPOTHESIS.findall(hypotheses))
    named = set(_HYPOTHESIS.findall(" ".join(verdicts)))
    # A program may print its verdicts without the numbers of the hypotheses.
    return bool(verdicts) and (wanted <= named or (not named and len(verdicts) >= len(wanted)))


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def challenge(
    decision: str,
    doubt: Doubt,
    evidence: str,
    *,
    challenger: Ask,
    defender: Ask,
    judge: Ask,
) -> Challenge:
    """Argue *decision* once against its alternative. It changes only if a third vendor says so."""
    models: list[str] = []
    said: dict[str, str] = {}

    def ask(speaker: Ask, prompt: str) -> dict[str, Any]:
        used: list[str] = []

        def text(question: str) -> str:
            reply = speaker(question)
            used.append(reply.model)
            return reply.text

        answer = ask_json(text, prompt)
        models.extend(used[-1:] if answer else ())
        return answer

    def stays(outcome: str, after: str = decision, quote: str = "") -> Challenge:
        return Challenge(decision, after, doubt, outcome, quote=quote, models=tuple(models), **said)

    common = {
        "evidence": wrap_untrusted(evidence, "evidence"),
        "decision": decision.upper(),
        "alternative": doubt.alternative.upper(),
    }
    attack = ask(challenger, _CHALLENGE.format(reason=doubt.reason, **common))
    said["challenge"] = _text(attack.get("argument"))
    if not attack:
        return stays("the challenger gave no answer")
    if not said["challenge"]:
        return stays("the challenger found no case against the decision")
    if not quote_in_text(_text(attack.get("quote")), evidence):
        return stays("the challenger quoted something that is not in the evidence")

    argument = wrap_untrusted(said["challenge"], "argument")
    answer = ask(defender, _DEFENCE.format(argument=argument, **common))
    said["defence"] = _text(answer.get("argument"))
    if not said["defence"]:
        return stays("nobody defended the decision")
    if len({provider_family(m) for m in models}) < 2:
        return stays("both sides were argued by one vendor")

    sides = [(decision, said["defence"]), (doubt.alternative, said["challenge"])]
    # Fixed by the text, so that the order says nothing.
    if hashlib.sha256(said["challenge"].encode()).digest()[0] % 2:
        sides.reverse()
    (a, for_a), (b, for_b) = sides
    ruling = ask(
        judge,
        _JUDGEMENT.format(
            evidence=common["evidence"],
            a=a.upper(),
            b=b.upper(),
            argument_a=wrap_untrusted(for_a, "argument"),
            argument_b=wrap_untrusted(for_b, "argument"),
        ),
    )
    if not ruling:
        return stays("the judge gave no answer")
    if len({provider_family(m) for m in models}) < 3:
        return stays("the judge is from the vendor of one side")
    chosen = {"a": a, "b": b}.get(_text(ruling.get("answer")).strip(" .").lower())
    quote = _text(ruling.get("quote"))
    if chosen is None:
        return stays("the judge chose neither side")
    if not quote_in_text(quote, evidence):
        return stays("the judge quoted something that is not in the evidence")
    if chosen == decision:
        return stays("the judge upheld the decision", quote=quote)
    return stays("the judge chose the alternative", chosen, quote)
