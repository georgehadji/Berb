"""A reviewer's comment on a paper, and the only ways its status can change.

Models raise comments and answer questions. Whether a comment is confirmed is decided here.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields, replace
from enum import StrEnum
from typing import Any

from berb.integrity.anchors import normalize_text, quote_in_text

_SAME_CLAIM = 0.5
"""Share of common words from which two comments on one passage count as the same."""


class ObjectionSeverity(StrEnum):
    SERIOUS = "serious"
    """A result, a method or a conclusion could be wrong."""

    MINOR = "minor"


class EvidenceKind(StrEnum):
    """What decides the comment."""

    NUMBER = "number"
    PROGRAM = "program"
    SOURCE = "source"
    ARGUMENT = "argument"


class Status(StrEnum):
    RAISED = "raised"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    UNDECIDED = "undecided"
    RESOLVED = "resolved"


_NEXT: dict[Status, frozenset[Status]] = {
    Status.RAISED: frozenset({Status.CONFIRMED, Status.REJECTED, Status.UNDECIDED}),
    Status.UNDECIDED: frozenset({Status.CONFIRMED, Status.REJECTED, Status.UNDECIDED}),
    Status.CONFIRMED: frozenset({Status.RESOLVED}),
    # Settled comments come back only as raised again, with new evidence.
    Status.REJECTED: frozenset({Status.RAISED}),
    Status.RESOLVED: frozenset({Status.RAISED}),
}


class Side(StrEnum):
    PAPER = "paper"
    COMMENT = "comment"
    NEITHER = "neither"


@dataclass(frozen=True)
class Measurement:
    """Which measured values a number in the paper comes from."""

    stated: str
    """The number as the paper writes it."""

    operation: str
    """'value', 'difference' (a - b), 'ratio' (a / b) or 'percent' (100 (a - b) / b)."""

    quantity: str
    conditions: tuple[str, ...]


@dataclass(frozen=True)
class Objection:
    id: str
    passage: str
    """Exact words of the paper."""

    claim: str
    severity: ObjectionSeverity
    kind: EvidenceKind
    question: str
    """Neutral, and answerable from the evidence."""

    if_paper_right: str
    if_comment_right: str
    raised_by: tuple[str, ...]
    measurement: Measurement | None = None
    cite_key: str = ""
    status: Status = Status.RAISED

    def moved_to(self, status: Status) -> Objection:
        if status not in _NEXT[self.status]:
            raise ValueError(f"A comment cannot go from {self.status} to {status}")
        return replace(self, status=status)


@dataclass(frozen=True)
class Answer:
    side: Side
    quote: str = ""
    """What the evidence says, in its own words."""

    by: str = ""
    verified: bool = False
    """Code found the quote in the evidence, or computed the answer itself."""


def settle(objection: Objection, answer: Answer | None) -> Objection:
    """Without an answer that code could verify the comment stays undecided."""
    if answer is None or not answer.verified or answer.side is Side.NEITHER:
        return objection.moved_to(Status.UNDECIDED)
    return objection.moved_to(Status.CONFIRMED if answer.side is Side.COMMENT else Status.REJECTED)


def objection_from_dict(raw: Mapping[str, Any]) -> Objection:
    """Inverse of ``dataclasses.asdict``; further keys are ignored. Raises on a broken entry."""
    values = {f.name: raw[f.name] for f in fields(Objection)}
    measured = values["measurement"]
    return Objection(
        **values
        | {
            "severity": ObjectionSeverity(values["severity"]),
            "kind": EvidenceKind(values["kind"]),
            "status": Status(values["status"]),
            "raised_by": tuple(values["raised_by"]),
            "measurement": measured
            and Measurement(**measured | {"conditions": tuple(measured["conditions"])}),
        }
    )


def _text(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _read_measurement(raw: object, passage: str) -> Measurement | None:
    if not isinstance(raw, Mapping):
        return None
    conditions = raw.get("conditions")
    if not isinstance(conditions, list) or not all(isinstance(c, str) for c in conditions):
        return None
    stated = _text(raw.get("stated"))
    if not stated or normalize_text(stated) not in normalize_text(passage):
        return None
    return Measurement(
        stated, _text(raw.get("operation")), _text(raw.get("quantity")), tuple(conditions)
    )


def read_objection(raw: Mapping[str, Any], paper: str, raised_by: str) -> Objection | None:
    """The comment in *raw*, or None if it quotes no passage of *paper* or asks nothing."""
    passage = raw.get("passage")
    if not isinstance(passage, str) or not quote_in_text(passage, paper):
        return None
    texts = [_text(raw.get(k)) for k in ("claim", "question", "if_paper_right", "if_comment_right")]
    claim, question, if_paper, if_comment = texts
    if not all(texts) or normalize_text(if_paper) == normalize_text(if_comment):
        return None
    try:
        severity = ObjectionSeverity(_text(raw.get("severity")).lower())
        kind = EvidenceKind(_text(raw.get("kind")).lower())
    except ValueError:
        return None
    return Objection(
        id=hashlib.sha256(normalize_text(f"{passage}|{claim}").encode()).hexdigest()[:8],
        passage=passage.strip(),
        claim=claim,
        severity=severity,
        kind=kind,
        question=question,
        if_paper_right=if_paper,
        if_comment_right=if_comment,
        raised_by=(raised_by,),
        measurement=_read_measurement(raw.get("measurement"), passage),
        cite_key=_text(raw.get("cite_key")),
    )


def same_fault(a: Objection, b: Objection) -> bool:
    """Whether two comments are about the same fault in the same passage."""
    first, second = normalize_text(a.passage), normalize_text(b.passage)
    if a.kind is not b.kind or not (first in second or second in first):
        return False
    words_a, words_b = (set(re.findall(r"\w{3,}", o.claim.lower())) for o in (a, b))
    return len(words_a & words_b) >= _SAME_CLAIM * max(1, min(len(words_a), len(words_b)))


def merged(objections: Iterable[Objection]) -> list[Objection]:
    """One comment for each fault, with everyone who raised it and the gravest severity."""
    kept: list[Objection] = []
    for new in objections:
        for i, old in enumerate(kept):
            if same_fault(old, new):
                serious = ObjectionSeverity.SERIOUS in (old.severity, new.severity)
                kept[i] = replace(
                    old,
                    raised_by=tuple(dict.fromkeys((*old.raised_by, *new.raised_by))),
                    severity=ObjectionSeverity.SERIOUS if serious else old.severity,
                    measurement=old.measurement or new.measurement,
                    cite_key=old.cite_key or new.cite_key,
                )
                break
        else:
            kept.append(new)
    return kept
