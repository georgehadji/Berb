"""The correction loop: answer confirmed comments, have the whole text read again, stop honestly.

Agreement means that critics of two vendors have read the final text and that no serious comment is
open. Every other end has its own reason. Calls to models are passed in; the rules are here.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any

from berb.review.corrections import Guard, Proposal, correct
from berb.review.objections import Objection, ObjectionSeverity, Status, same_fault

_MIN_VENDORS = 2


class Stop(StrEnum):
    CONVERGED = "converged"
    """The only one that may be called agreement."""

    BUDGET = "budget"
    REVIEWERS_UNAVAILABLE = "reviewers_unavailable"
    NEEDS_PERSON = "needs_person"
    STALLED = "stalled"
    ROUND_LIMIT = "round_limit"


@dataclass(frozen=True)
class LoopState:
    paper: str
    objections: tuple[Objection, ...]
    readers: frozenset[str]
    """The vendors whose critics have read exactly this text."""

    wishes: Mapping[str, str] = field(default_factory=dict)
    """Faults that code found in the draft, by id. They are handed over once."""

    for_person: Mapping[str, str] = field(default_factory=dict)
    """Comments that only a person can settle, and why."""

    refused: Mapping[str, str] = field(default_factory=dict)
    """Comments whose last correction was undone, and why."""

    measured: frozenset[str] = frozenset()
    """Comments that an extra run has given a number for. Each gets one run."""

    round: int = 0
    stalled: bool = False
    """The last round settled nothing and changed nothing."""

    @property
    def open(self) -> tuple[Objection, ...]:
        """The serious comments that keep the critics and the paper apart."""
        return tuple(
            o
            for o in self.objections
            if o.severity is ObjectionSeverity.SERIOUS
            and o.status in (Status.CONFIRMED, Status.UNDECIDED)
        )

    @property
    def to_answer(self) -> tuple[Objection, ...]:
        """The open comments that a correction could settle."""
        return tuple(
            o for o in self.open if o.status is Status.CONFIRMED and o.id not in self.for_person
        )


@dataclass(frozen=True)
class Reading:
    """What critics said about one version of the paper."""

    vendors: frozenset[str]
    raised: tuple[Objection, ...]


@dataclass(frozen=True)
class ConsensusResult:
    state: LoopState
    stop: Stop


Propose = Callable[[LoopState, Sequence[Objection]], Mapping[str, Proposal]]
"""The state and the minor comments to hand over; returns the author's answer to each point."""

Measure = Callable[[Objection, str], str]
"""Makes an extra run for a comment, given why; returns "" or the reason why there is no result."""


def no_experiments(_: Objection, why: str) -> str:
    return why


def next_step(state: LoopState, *, max_rounds: int, money: bool) -> Stop | None:
    """Why the loop ends here, or None if another round makes sense."""
    read_by_enough = len(state.readers) >= _MIN_VENDORS
    work = bool(state.to_answer or state.wishes)
    if read_by_enough and not state.open and not state.wishes:
        return Stop.CONVERGED
    if not money and (work or not read_by_enough):
        return Stop.BUDGET
    if not read_by_enough:
        return Stop.REVIEWERS_UNAVAILABLE
    if not work:
        return Stop.NEEDS_PERSON
    if state.stalled:
        return Stop.STALLED
    return Stop.ROUND_LIMIT if state.round >= max_rounds else None


def unknown(raised: Sequence[Objection], known: Sequence[Objection]) -> list[Objection]:
    """The comments that are not already decided, open or with a person.

    A resolved comment that comes back counts as new: its correction did not convince.
    """
    standing = [o for o in known if o.status is not Status.RESOLVED]
    return [new for new in raised if not any(same_fault(new, old) for old in standing)]


def reach_consensus(
    state: LoopState,
    *,
    propose: Propose,
    guard: Guard,
    read: Callable[[LoopState], Reading],
    check: Callable[[str, Sequence[Objection]], Sequence[Objection]],
    has_money: Callable[[], bool],
    record: Callable[[dict[str, Any]], None],
    max_rounds: int,
    measure: Measure = no_experiments,
) -> ConsensusResult:
    """Correct the paper round by round until :func:`next_step` gives a reason to stop.

    *check* decides the serious ones of new comments on the given paper. A comment that *measure*
    found a number for goes back to the author in the next round.
    """
    while (stop := next_step(state, max_rounds=max_rounds, money=has_money())) is None:
        before = state
        minor = [o for o in state.objections if o.status is Status.RAISED and state.round == 0]
        proposals = propose(state, minor)
        by_id = {o.id: o for o in state.objections}
        corrected = correct(state.paper, proposals, by_id, guard)
        confirmed = {o.id for o in state.to_answer}
        handed_over: dict[str, str] = {}
        measured: set[str] = set()
        for key, p in proposals.items():
            if p.action == "edit" or key not in confirmed:
                continue
            why = p.why
            if p.action == "experiment" and key not in state.measured:
                why = measure(by_id[key], p.why)
                if not why:
                    measured.add(key)
                    continue
            handed_over[key] = f"{p.action}: {why}"
        state = replace(
            state,
            paper=corrected.paper,
            objections=tuple(
                o.moved_to(Status.RESOLVED)
                if o.status is Status.CONFIRMED and o.id in corrected.answered
                else o
                for o in state.objections
            ),
            wishes={} if proposals else state.wishes,
            for_person={**state.for_person, **handed_over},
            refused={k: why for k, why in corrected.refused.items() if k in confirmed},
            measured=state.measured | measured,
            round=state.round + 1,
        )
        changed = state.paper != before.paper
        new: Sequence[Objection] = ()
        if changed:
            reading = read(state)
            new = check(state.paper, unknown(reading.raised, state.objections))
            state = replace(state, readers=reading.vendors, objections=(*state.objections, *new))
        state = replace(state, stalled=not (changed or handed_over or measured))
        record(
            {
                "round": state.round,
                "answers": {k: [p.action, p.why] for k, p in proposals.items()},
                "corrected": sorted(corrected.answered),
                "refused": dict(corrected.refused),
                "measured": sorted(measured),
                "readers": sorted(state.readers) if changed else [],
                "new": {o.id: [o.status.value, o.claim] for o in new},
                "open": [o.id for o in state.open],
            }
        )
    record({"stop": stop.value, "rounds": state.round, "open": [o.id for o in state.open]})
    return ConsensusResult(state, stop)
