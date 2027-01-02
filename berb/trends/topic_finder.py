"""Research topics, from the model's own ideas and from what papers leave open.

A model reads recent abstracts and copies the sentences that state an open
question, a limitation or a contradiction. The code checks that each sentence
is really there. A second call turns the checked gaps into topics, and a topic
that rests on no checked gap is dropped.

A separate call asks for topics without showing any paper. In the back-test of
2027-01-02 a researcher rated those topics higher (mean 4.5 of 5, 8 topics) than
the topics from gaps (3.6, 5 topics), so they come first.

On request, a base model also invents abstracts (:mod:`berb.trends.topic_drafts`), and a
third call turns the best ideas among them into topics.

On request, the model also carries a solved problem of a distant field over to ours
(:func:`analogous_topics`).

These topics are candidates: nothing here shows that they are new. That is the
job of :func:`berb.literature.novelty.check_novelty`.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from itertools import chain, zip_longest
from typing import Any

from berb.literature.models import Paper
from berb.literature.novelty import _pool, quote_in_paper
from berb.trends.topic_drafts import Draft
from berb.utils.model_json import ask_json, read_entries, read_number
from berb.utils.sanitize import wrap_untrusted

logger = logging.getLogger(__name__)

__all__ = [
    "Gap",
    "Prediction",
    "Topic",
    "TopicReport",
    "analogous_topics",
    "draft_topics",
    "find_topics",
    "free_topics",
]

_MAX_PAPERS = 80
_PAPERS_PER_CALL = 20
_ABSTRACT_CHARS = 2000
_KINDS = ("open_question", "limitation", "contradiction")

_GAP_PROMPT = """\
You are reading recent papers on: {fields}.

Find what they leave open. Report only:
- open_question: a question a paper says is unanswered or left for later
- limitation: a case a paper says its result does not cover
- contradiction: two papers whose results disagree

For each, copy the sentence that states it, word for word, from the title or
abstract. A contradiction needs one sentence from each of the two papers. Do not
report a gap that no sentence states. An empty list is a good answer.

{papers}

Reply with JSON only:
{{"gaps": [{{"kind": "open_question", "gap": "one sentence in your own words",
"quotes": {{"<paper number>": "<copied sentence>"}}}}]}}
"""

_RULES = """\
- be a numerical study: computation and simulation, not a proof or a laboratory experiment
- be about the field itself. Machine learning may be the method, if it is compared with an
  established method of the field
- finish within {max_hours:g} hours on one ordinary computer, all runs included
- ask one question, with a prediction that the computation can show to be wrong
- give each part of the prediction its own entry, with the outcome that refutes that part
- say where each number in a prediction comes from: a derivation, a published result that you
  name, or only a guess
- name the system or map and the parameter range, and define the measured quantity so that two
  people would compute the same value. Do not let one quantity stand for another, such as
  recurrence times for sticking times
- claim a cause only if the method changes that cause and keeps the rest equal. If it only
  compares quantities, claim that one predicts the other
- be worth publishing whichever way the result comes out
- go beyond repeating a published calculation with other parameter values
"""

_FIELDS = """\
"title": "...", "question": "...", "observable": "exact definition",
"predictions": [{{"claim": "...", "refuted_if": "...", "basis": "where its numbers come from"}}],
"method": "...", "hours": <number>, "if_confirmed": "what we learn",
"if_refuted": "what we learn\""""

_TOPIC_PROMPT = (
    """\
You are a senior researcher in: {fields}.

Propose up to {count} research topics that answer the gaps below. Each topic must:
"""
    + _RULES
    + """
Propose fewer topics rather than weak ones, and do not vary one idea.

{gaps}

Reply with JSON only:
{{"topics": [{{"""
    + _FIELDS
    + """,
"gaps": [<gap numbers>]}}]}}
"""
)

_FREE_PROMPT = (
    """\
You are a senior researcher in: {fields}.

Propose {count} original research topics in these fields. Each topic must:
"""
    + _RULES
    + """
Do not vary one idea.

Reply with JSON only:
{{"topics": [{{"""
    + _FIELDS
    + """}}]}}
"""
)

_DRAFT_PROMPT = (
    """\
You are a senior researcher in: {fields}.

Below are {total} abstracts that a language model invented. Nothing in them was ever
computed: no result, number or reference in them is a fact. Use them only as raw ideas.

Pick the ideas that are most original and worth publishing, and turn them into {count}
research topics. Each topic must:
"""
    + _RULES
    + """
Propose fewer topics rather than weak ones, and do not vary one idea. Name the drafts that
each topic comes from.

{drafts}

Reply with JSON only:
{{"topics": [{{"""
    + _FIELDS
    + """,
"drafts": [<draft numbers>]}}]}}
"""
)


_ANALOGY_PROMPT = (
    """\
You are a senior researcher in: {fields}.

Propose {count} research topics by analogy. For each, take a question that a distant field of
science has solved and that has the same structure as an open question in ours. Say which object
there corresponds to which object here, and what the solution there then predicts here. Look for a
shared structure, such as the same equation, conservation law, hierarchy or scaling, not for shared
words. Say also where the analogy breaks, and test the prediction where it could break. Use a
different distant field for each topic. Each topic must:
"""
    + _RULES
    + """
Propose fewer topics rather than weak ones.

Reply with JSON only:
{{"topics": [{{"""
    + _FIELDS
    + """,
"analogy": {{"field": "the distant field", "solved": "what is known there",
"mapping": "what corresponds to what", "breaks": "where the analogy could fail"}}}}]}}
"""
)


def cite(paper: Paper) -> str:
    """The paper's title with its year, venue and link."""
    source = ", ".join(str(x) for x in (paper.year, paper.venue, paper.url) if x)
    return paper.title + (f" ({source})" if source else "")


@dataclass(frozen=True)
class Gap:
    """Something published work leaves open, with the sentences that say so."""

    kind: str
    text: str
    quotes: tuple[tuple[Paper, str], ...]


@dataclass(frozen=True)
class Prediction:
    """One part of a prediction, with the outcome that refutes that part."""

    claim: str
    refuted_if: str
    basis: str
    """Where the model says its numbers come from. Nothing checks this."""


@dataclass(frozen=True)
class Topic:
    """A candidate topic and the gaps it answers. A topic of the model's own has none."""

    title: str
    question: str
    observable: str
    """The definition of the measured quantity."""
    predictions: tuple[Prediction, ...]
    method: str
    hours: float
    """The model's own estimate. Only a small test run can confirm it."""
    if_confirmed: str
    if_refuted: str
    gaps: tuple[Gap, ...]
    drafts: tuple[str, ...] = ()
    """Titles of the invented abstracts it comes from."""
    analogy: Mapping[str, str] = field(default_factory=dict)
    """The solved problem of another field it was carried over from, by the model's own account."""

    @property
    def prediction(self) -> str:
        """All parts of the prediction, each with the outcome that refutes it."""
        return " ".join(f"{p.claim} (Refuted if: {p.refuted_if})" for p in self.predictions)

    def to_dict(self) -> dict[str, Any]:
        """Return the topic as JSON-ready data."""
        return {
            "title": self.title,
            "question": self.question,
            "observable": self.observable,
            "prediction": self.prediction,
            "predictions": [asdict(p) for p in self.predictions],
            "method": self.method,
            "estimated_hours": self.hours,
            "if_confirmed": self.if_confirmed,
            "if_refuted": self.if_refuted,
            "gaps": [
                {
                    "kind": g.kind,
                    "gap": g.text,
                    "sources": [{"paper": p.to_dict(), "quote": q} for p, q in g.quotes],
                }
                for g in self.gaps
            ],
            "drafts": list(self.drafts),
            "analogy": dict(self.analogy),
        }

    def to_lines(self) -> list[str]:
        """Return the topic as Markdown lines, without its title."""
        lines = [
            f"\n{self.question}\n",
            f"- **Measured quantity:** {self.observable}",
            *(
                line
                for p in self.predictions
                for line in (
                    f"- **Prediction (a hypothesis):** {p.claim}",
                    f"  - Refuted if: {p.refuted_if}",
                    f"  - Basis of its numbers, by the model's own account: {p.basis}",
                )
            ),
            f"- **Method:** {self.method}",
            f"- **Estimated computing time:** {self.hours:g} hours (the model's estimate)",
            f"- **If confirmed:** {self.if_confirmed}",
            f"- **If refuted:** {self.if_refuted}",
            "\nWhat is open:\n"
            if self.gaps
            else "\nFrom abstracts that a base model invented, not from published work: "
            + "; ".join(self.drafts)
            if self.drafts
            else "\nBy analogy, in the model's own account that nothing checked: in "
            + "{field}, {solved} Mapping: {mapping} It could fail: {breaks}".format(**self.analogy)
            if self.analogy
            else "\nThe model's own idea: no published sentence states this gap.",
        ]
        for gap in self.gaps:
            lines.append(f"- {gap.text} ({gap.kind.replace('_', ' ')})")
            lines += [f'  - "{quote}" {cite(paper)}' for paper, quote in gap.quotes]
        return lines


@dataclass(frozen=True)
class TopicReport:
    """The topics, and how much they are based on."""

    fields: tuple[str, ...]
    topics: tuple[Topic, ...] = ()
    gaps: tuple[Gap, ...] = ()
    papers_read: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Return the report as JSON-ready data."""
        return {
            "fields": list(self.fields),
            "papers_read": self.papers_read,
            "gaps_found": len(self.gaps),
            "novelty": "not checked",
            "topics": [t.to_dict() for t in self.topics],
        }

    def to_markdown(self) -> str:
        """Return the topics for a person to read."""
        lines = [
            f"# Candidate topics: {', '.join(self.fields)}",
            f"\nRead {self.papers_read} abstracts and found {len(self.gaps)} gaps. "
            "Not checked for novelty yet.",
        ]
        if not self.topics:
            lines.append("\nNo topic found.")
        for number, t in enumerate(self.topics, 1):
            lines += [f"\n## {number}. {t.title}", *t.to_lines()]
        return "\n".join(lines) + "\n"


def _collect(
    fields: Sequence[str], search: Callable[[str], list[Paper]], year_max: int
) -> list[Paper]:
    """Recent papers with an abstract, taking turns between the fields."""
    found: list[list[Paper]] = []
    for name in fields:
        try:
            papers = search(name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Topic search: %r failed: %s", name, exc)
            continue
        if year_max:
            # An unknown year may be later than the cutoff.
            papers = [p for p in papers if 0 < p.year <= year_max]
        # Citations would favour old papers, whose open questions may be closed.
        found.append(sorted(papers, key=lambda p: (p.year, p.citation_count), reverse=True))
    in_turn = [p for p in chain.from_iterable(zip_longest(*found)) if p is not None]
    return [p for p in _pool(in_turn) if p.abstract][:_MAX_PAPERS]


def _read_gaps(fields: str, papers: Sequence[Paper], ask: Callable[[str], str]) -> list[Gap]:
    """The gaps that *papers* state, each with sentences that really occur in them."""
    listing = "\n\n".join(
        f"[{n}] {p.title}\n{p.abstract[:_ABSTRACT_CHARS]}" for n, p in enumerate(papers, 1)
    )
    payload = ask_json(
        ask,
        _GAP_PROMPT.format(
            fields=fields, papers=wrap_untrusted(listing, "paper titles and abstracts")
        ),
    )
    gaps: list[Gap] = []
    for entry in read_entries(payload, "gaps"):
        kind, text, quotes = entry.get("kind"), _text(entry, "gap"), entry.get("quotes")
        if kind not in _KINDS or not text or not isinstance(quotes, dict):
            continue
        checked = tuple(
            (papers[number - 1], str(quote).strip())
            for key, quote in quotes.items()
            if (number := read_number(key, len(papers)))
            and quote_in_paper(str(quote), papers[number - 1])
        )
        if len(checked) >= (2 if kind == "contradiction" else 1):
            gaps.append(Gap(kind, text, checked))
    return gaps


def _text(entry: Mapping[str, Any], key: str) -> str:
    value = entry.get(key)
    return " ".join(value.split()) if isinstance(value, str) else ""


def _topic(entry: Mapping[str, Any], gaps: Sequence[Gap], max_hours: float) -> Topic | None:
    """The topic, or None if it is incomplete, too long to compute or rests on none of *gaps*."""
    title, question, observable, method, confirmed, refuted = (
        _text(entry, key)
        for key in ("title", "question", "observable", "method", "if_confirmed", "if_refuted")
    )
    parts = read_entries(entry, "predictions")
    predictions = tuple(
        Prediction(claim, refuted_if, _text(part, "basis") or "none given")
        for part in parts
        if (claim := _text(part, "claim")) and (refuted_if := _text(part, "refuted_if"))
    )
    if len(predictions) < len(parts):
        return None  # a part that nothing can refute
    if not all((title, question, observable, predictions, method, confirmed, refuted)):
        return None
    try:
        hours = float(entry.get("hours") or 0)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(hours) and 0 < hours <= max_hours):
        return None
    listed = entry.get("gaps")
    numbers = dict.fromkeys(
        read_number(n, len(gaps)) for n in (listed if isinstance(listed, list) else ())
    )
    basis = tuple(gaps[n - 1] for n in numbers if n)
    if gaps and not basis:
        return None
    return Topic(title, question, observable, predictions, method, hours, confirmed, refuted, basis)


def _usable(payload: Mapping[str, Any], gaps: Sequence[Gap], max_hours: float) -> list[Topic]:
    """The topics of a reply that pass the rules the code can check."""
    entries = read_entries(payload, "topics")
    topics = [t for e in entries if (t := _topic(e, gaps, max_hours))]
    if len(topics) < len(entries):
        logger.info("Topic search: dropped %d unusable topics", len(entries) - len(topics))
    return topics


def free_topics(
    fields: Sequence[str], propose: Callable[[str], str], *, count: int = 8, max_hours: float = 24
) -> list[Topic]:
    """Topics from the model alone. They rest on no gap, so check their novelty."""
    prompt = _FREE_PROMPT.format(fields=", ".join(fields), count=count, max_hours=max_hours)
    return _usable(ask_json(propose, prompt), (), max_hours)[:count]


def draft_topics(
    fields: Sequence[str],
    drafts: Sequence[Draft],
    propose: Callable[[str], str],
    *,
    count: int = 8,
    max_hours: float = 24,
) -> list[Topic]:
    """Topics from invented abstracts. One that names no draft is dropped."""
    if not drafts:
        return []
    listing = "\n\n".join(f"[{n}] {d.title}\n{d.abstract}" for n, d in enumerate(drafts, 1))
    prompt = _DRAFT_PROMPT.format(
        fields=", ".join(fields),
        total=len(drafts),
        count=count,
        max_hours=max_hours,
        drafts=wrap_untrusted(listing, "invented abstracts"),
    )
    topics: list[Topic] = []
    for entry in read_entries(ask_json(propose, prompt), "topics"):
        listed = entry.get("drafts")
        numbers = dict.fromkeys(
            read_number(n, len(drafts)) for n in (listed if isinstance(listed, list) else ())
        )
        titles = tuple(drafts[n - 1].title for n in numbers if n)
        if titles and (topic := _topic(entry, (), max_hours)):
            topics.append(replace(topic, drafts=titles))
    return topics[:count]


def analogous_topics(
    fields: Sequence[str], propose: Callable[[str], str], *, count: int = 8, max_hours: float = 24
) -> list[Topic]:
    """Topics carried over from solved problems of distant fields.

    One is dropped if it does not say what corresponds to what, or if its source is one of *fields*.
    """
    prompt = _ANALOGY_PROMPT.format(fields=", ".join(fields), count=count, max_hours=max_hours)
    own = {name.strip().lower() for name in fields}
    topics: list[Topic] = []
    for entry in read_entries(ask_json(propose, prompt), "topics"):
        raw = entry.get("analogy")
        raw = raw if isinstance(raw, dict) else {}
        analogy = {key: _text(raw, key) for key in ("field", "solved", "mapping", "breaks")}
        if not all(analogy.values()) or analogy["field"].lower() in own:
            continue
        if topic := _topic(entry, (), max_hours):
            topics.append(replace(topic, analogy=analogy))
    return topics[:count]


def find_topics(
    fields: Sequence[str],
    *,
    search: Callable[[str], list[Paper]],
    read: Callable[[str], str],
    propose: Callable[[str], str],
    count: int = 8,
    max_hours: float = 24,
    year_max: int = 0,
    free: bool = True,
    draft: Callable[[Sequence[Paper]], list[Draft]] | None = None,
    by_analogy: bool = False,
) -> TopicReport:
    """Propose research topics: the model's own, and answers to what recent papers leave open.

    Args:
        fields: Research fields; each is one literature search.
        search: Finds papers for a field.
        read: Sends a prompt to the model that reads abstracts.
        propose: Sends a prompt to the model that proposes topics.
        count: The most topics to return.
        max_hours: Drop topics that need more computing time on one computer.
        year_max: Leave out papers after this year, and papers without a year. 0 keeps all.
        free: Also ask the model for topics of its own. They take turns with the
            topics from gaps, and fill the places that those leave empty.
        draft: Writes invented abstracts in the style of the papers found. Topics from
            them take turns with the others.
        by_analogy: Also carry over solved problems of distant fields. They take turns too.

    Returns:
        The report.
    """
    names = ", ".join(fields)
    papers = _collect(fields, search, year_max)
    gaps = [
        gap
        for start in range(0, len(papers), _PAPERS_PER_CALL)
        for gap in _read_gaps(names, papers[start : start + _PAPERS_PER_CALL], read)
    ]
    topics: list[Topic] = []
    if gaps:
        listing = "\n\n".join(
            f"[{n}] {g.kind}: {g.text}\n"
            + "\n".join(
                f'  "{quote}" ({p.title}, {p.year or "year unknown"})' for p, quote in g.quotes
            )
            for n, g in enumerate(gaps, 1)
        )
        payload = ask_json(
            propose,
            _TOPIC_PROMPT.format(
                fields=names,
                count=count,
                max_hours=max_hours,
                gaps=wrap_untrusted(listing, "gaps in published papers"),
            ),
        )
        topics = _usable(payload, gaps, max_hours)
    own = free_topics(fields, propose, count=count, max_hours=max_hours) if free else []
    drafted = draft_topics(
        fields, draft(papers) if draft else [], propose, count=count, max_hours=max_hours
    )
    carried = (
        analogous_topics(fields, propose, count=count, max_hours=max_hours) if by_analogy else []
    )
    topics = [t for turn in zip_longest(own, drafted, carried, topics) for t in turn if t]
    return TopicReport(tuple(fields), tuple(topics[:count]), tuple(gaps), len(papers))
