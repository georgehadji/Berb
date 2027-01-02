"""Corrections of single passages that answer confirmed comments on a paper.

A model proposes the new wording. Code replaces only the quoted passages, one at a time, and undoes
each one that loses a citation or brings in a number that nothing supports.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from berb.experiment.supplement import LABEL
from berb.review.objections import Objection
from berb.review.panel import Ask
from berb.utils.model_json import ask_json, read_entries
from berb.utils.sanitize import wrap_untrusted

Guard = Callable[[str, str, Objection | None], str]
"""Text before, text after, and the comment answered; returns why the change is refused, or ""."""

# The paper comes first: providers charge less for a beginning they have seen before.
_PROMPT = """{paper}

{results}

You are the author of the paper above, and the measured results are below it. Answer these points:

{points}

For each point choose one action:
- "edit": change the wording. Correct what is wrong, limit a claim to what was shown, or add the
  missing limitation or parameter. Change every other place that says the same thing too: title,
  abstract, conclusion, captions. Change nothing else.
- "experiment": only a number that was not measured could answer it, and a small run could give it.
- "person": an honest answer changes the main question, a hypothesis or a rule that was fixed before
  the results.

If the evidence of a point holds a small extra run, answer the point with an edit that states what it
measured and, in the same edit, that it was "{label}". It decides no hypothesis, and no verdict may
change because of it.

Prefer "edit": a claim can almost always be limited to what the results show. Never invent a number,
a source or a result. Use only numbers from the paper, the results or the point itself. Keep every
citation unless the point is about it. Do not write about reviewers or about this revision.
For a point marked minor, change only the wording, and only if the point is right.

Reply with JSON only:
{{"answers": [{{"id": "id of the point", "action": "edit, experiment or person",
  "why": "one sentence",
  "edits": [{{"passage": "whole sentences copied exactly from the paper, long enough to occur
    once", "text": "what stands there instead"}}]}}]}}"""


@dataclass(frozen=True)
class Edit:
    passage: str
    text: str


@dataclass(frozen=True)
class Proposal:
    """What the author wants to do about one point."""

    action: str
    why: str = ""
    edits: tuple[Edit, ...] = ()


@dataclass(frozen=True)
class Corrected:
    paper: str
    answered: frozenset[str] = frozenset()
    """Points of which every edit was made."""

    refused: Mapping[str, str] = field(default_factory=dict)
    """Points with an edit that was undone, and why."""


def _point(key: str, objection: Objection, evidence: str, refused: str) -> dict[str, str]:
    point = {"id": key, "passage": objection.passage, "point": objection.claim}
    point |= {"evidence": evidence} if evidence else {}
    return point | ({"your last answer was refused": refused} if refused else {})


def propose(
    paper: str,
    results: str,
    ask: Ask,
    *,
    confirmed: Sequence[Objection],
    minor: Sequence[Objection] = (),
    wishes: Mapping[str, str] | None = None,
    evidence: Mapping[str, str] | None = None,
    refused: Mapping[str, str] | None = None,
) -> dict[str, Proposal]:
    """The author's answer to each point, by its id. Empty if there was no usable reply.

    *wishes* are faults that code found, by an id of their own.
    """
    evidence, refused = evidence or {}, refused or {}
    points = [_point(o.id, o, evidence.get(o.id, ""), refused.get(o.id, "")) for o in confirmed]
    points += [{"id": key, "point": text} for key, text in (wishes or {}).items()]
    points += [_point(o.id, o, "", "") | {"weight": "minor"} for o in minor]
    reply = ask_json(
        lambda text: ask(text).text,
        _PROMPT.format(
            paper=wrap_untrusted(paper, "paper"),
            results=wrap_untrusted(results, "results"),
            label=LABEL,
            points=wrap_untrusted(json.dumps(points, ensure_ascii=False, indent=1), "points"),
        ),
    )
    known = {point["id"] for point in points}
    found: dict[str, Proposal] = {}
    for entry in read_entries(reply, "answers"):
        key, action = str(entry.get("id")), str(entry.get("action")).strip().lower()
        if key not in known or action not in ("edit", "experiment", "person"):
            continue
        edits = tuple(
            Edit(e["passage"], e["text"])
            for e in read_entries(entry, "edits")
            if isinstance(e.get("passage"), str) and isinstance(e.get("text"), str)
        )
        why = entry.get("why")
        found[key] = Proposal(action, why.strip() if isinstance(why, str) else "", edits)
    return found


def replace_passage(paper: str, edit: Edit) -> str | None:
    """*paper* with the passage replaced, or None unless it occurs exactly once."""
    words = edit.passage.split()
    if not words:
        return None
    places = list(re.finditer(r"\s+".join(map(re.escape, words)), paper))
    if len(places) != 1:
        return None
    (place,) = places
    return paper[: place.start()] + edit.text.strip() + paper[place.end() :]


def correct(
    paper: str,
    proposals: Mapping[str, Proposal],
    objections: Mapping[str, Objection],
    guard: Guard,
) -> Corrected:
    """Make every proposed edit that passes *guard*. One that fails is undone alone."""
    answered: set[str] = set()
    refused: dict[str, str] = {}
    for key, proposal in proposals.items():
        if proposal.action != "edit":
            continue
        if not proposal.edits:
            refused[key] = "it held no edit"
            continue
        for edit in proposal.edits:
            after = replace_passage(paper, edit)
            fault = (
                "the passage does not occur exactly once in the paper"
                if after is None
                else "it changed nothing"
                if after == paper
                else guard(paper, after, objections.get(key))
            )
            if fault or after is None:
                refused[key] = f"{fault}: {edit.passage[:200]}"
            else:
                paper = after
        if key not in refused:
            answered.add(key)
    return Corrected(paper, frozenset(answered), refused)
