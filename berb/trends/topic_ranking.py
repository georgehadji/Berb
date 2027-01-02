"""Keep the topics that are new, and rank them by journal fit and score.

A topic is dropped if published work already covers it. Topics for which a target
journal published related papers recently come before the others; a new topic can
be good without them. The model reads and scores; the code counts the papers.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import zip_longest
from typing import Any

from berb.literature.models import Paper
from berb.literature.novelty import (
    Claim,
    Match,
    NoveltyReport,
    Overlap,
    _pool,
    check_novelty,
    first_papers,
)
from berb.trends.topic_finder import Topic, cite
from berb.utils.model_json import ask_json, read_number, read_strings
from berb.utils.sanitize import wrap_untrusted

logger = logging.getLogger(__name__)

__all__ = ["DYNAMICS_JOURNALS", "Journal", "RankedTopic", "RankingReport", "rank_topics"]

_MIN_RELATED = 3
"""Related papers a journal needs in the searched years to count as a fit."""
_JUDGED_PAPERS = 60
_ABSTRACT_CHARS = 600
_SCORES = ("significance", "clarity", "robustness")

_ASSESS_PROMPT = """\
You are a strict referee. Assess this proposed numerical study.

Title: {title}
Question: {question}
Measured quantity: {observable}
Prediction: {prediction}
Method: {method}
If confirmed: {if_confirmed}
If refuted: {if_refuted}

Score each from 1 (poor) to 5 (excellent), with a one-sentence reason:
- significance: who would change what they do or believe if they knew the answer
- clarity: whether the system and the measured quantity are definite, and each part of the
  prediction has an outcome that refutes it
- robustness: whether the opposite result would be worth publishing too

List the main risks: what a referee would object to, and what could make the study fail.
Name a claim about a cause that the method cannot separate from a mere correlation.
{papers}
Reply with JSON only:
{{"significance": {{"score": 3, "reason": "..."}}, "clarity": {{"score": 3, "reason": "..."}},
"robustness": {{"score": 3, "reason": "..."}}, "risks": ["..."], "related": [<paper numbers>]}}
"""

_PAPERS_PROMPT = """
Then list under "related" the papers below whose readers would also read this study,
because they treat the same phenomenon, the same method or the same kind of system. They
need not ask the same question. Sharing only a general word such as "chaos" is not enough.

{papers}
"""


@dataclass(frozen=True)
class Journal:
    """A target journal, named as OpenAlex names it."""

    name: str
    issn: str
    caution: str = ""


# Names and ISSNs checked against OpenAlex on 2027-01-01.
DYNAMICS_JOURNALS = (
    Journal("Celestial Mechanics and Dynamical Astronomy", "0923-2958"),
    Journal("Icarus", "0019-1035", "needs clear relevance to planetary science"),
    Journal(
        "Chaos: An Interdisciplinary Journal of Nonlinear Science",
        "1054-1500",
        "must be readable by researchers from other fields",
    ),
    Journal("Physica D: Nonlinear Phenomena", "0167-2789"),
    Journal("Communications in Nonlinear Science and Numerical Simulation", "1007-5704"),
    Journal(
        "Nonlinearity",
        "0951-7715",
        "numerical work needs particular mathematical or physical interest",
    ),
    Journal("Physical Review E", "2470-0045", "needs a clear link to physics"),
    Journal("Nonlinear Dynamics", "0924-090X", "leans towards engineering"),
    Journal("International Journal of Bifurcation and Chaos", "0218-1274"),
    Journal(
        "Monthly Notices of the Royal Astronomical Society",
        "0035-8711",
        "needs an astronomical result",
    ),
    Journal("Astronomy and Astrophysics", "0004-6361", "needs an astronomical result"),
    Journal(
        "Chaos, Solitons & Fractals",
        "0960-0779",
        "rejects without review what shows no clear physical meaning",
    ),
    Journal("Regular and Chaotic Dynamics", "1560-3547", "asks for rigorous proofs"),
)


@dataclass(frozen=True)
class RankedTopic:
    """A topic with the evidence for and against it."""

    topic: Topic
    novelty: NoveltyReport
    scores: Mapping[str, tuple[int, str]] = field(default_factory=dict)
    """Score and reason by criterion."""
    journals: tuple[tuple[Journal, tuple[Paper, ...]], ...] = ()
    """Journals that fit, best first, with the related papers they published."""
    risks: tuple[str, ...] = ()
    rejected: str = ""
    """Why the topic was dropped. Empty if it passed."""
    poor_fit: bool = False
    """The journals were checked and none fits."""

    @property
    def overlap(self) -> Overlap:
        """How much of the topic published work covers."""
        return self.novelty.verdicts[0].overlap if self.novelty.verdicts else Overlap.UNKNOWN

    @property
    def total(self) -> int:
        """The sum of the scores."""
        return sum(score for score, _ in self.scores.values())

    def to_dict(self) -> dict[str, Any]:
        """Return the topic and its evidence as JSON-ready data."""
        return {
            **self.topic.to_dict(),
            "rejected": self.rejected,
            "total": self.total,
            "scores": {k: {"score": s, "reason": r} for k, (s, r) in self.scores.items()},
            "journals": [
                {"name": j.name, "caution": j.caution, "related": [p.to_dict() for p in papers]}
                for j, papers in self.journals
            ],
            "poor_journal_fit": self.poor_fit,
            "risks": list(self.risks),
            "novelty": self.novelty.to_dict(),
        }

    def to_lines(self) -> list[str]:
        """Return the topic and its evidence as Markdown lines, without its title."""
        lines = [*self.topic.to_lines(), f"\nPublished overlap: {self.overlap.value}\n"]
        lines.append(
            f"Based on {self.novelty.papers_found} papers from {len(self.novelty.queries)} searches. "
            "Older work, or work in other words, can be missed.\n"
        )
        matches = self.novelty.verdicts[0].matches if self.novelty.verdicts else ()
        for match in matches[:3]:
            lines.append(f"- {cite(match.paper)}")
            lines += [f'  - "{quote}"' for quote in match.quotes.values()]
        closest = self.novelty.verdicts[0].closest if self.novelty.verdicts else ()
        if closest:
            lines.append("\nClosest papers that cover no part of it:\n")
        for match in closest[:3]:
            lines += [f"- {cite(match.paper)}", f"  - Difference: {match.note}"]
        lines.append(f"\nScores, {self.total} of {5 * len(_SCORES)}:\n")
        lines += [f"- {name}: {score}. {why}" for name, (score, why) in self.scores.items()]
        if self.journals:
            lines.append("\nCandidate journals:\n")
        for journal, papers in self.journals[:3]:
            lines.append(
                f"- **{journal.name}**, {len(papers)} related papers"
                + (f" ({journal.caution})" if journal.caution else "")
            )
            lines += [f"  - {cite(p)}" for p in papers[:_MIN_RELATED]]
        if self.poor_fit:
            lines.append(
                f"\nNo target journal published {_MIN_RELATED} related papers in recent years."
            )
        if self.risks:
            lines += ["\nRisks:\n", *(f"- {risk}" for risk in self.risks)]
        return lines


@dataclass(frozen=True)
class RankingReport:
    """The topics that passed, best first, and the ones that did not."""

    ranked: tuple[RankedTopic, ...]
    rejected: tuple[RankedTopic, ...]
    journals_checked: bool = True

    def to_dict(self) -> dict[str, Any]:
        """Return the report as JSON-ready data."""
        return {
            "journals_checked": self.journals_checked,
            "topics": [t.to_dict() for t in self.ranked],
            "rejected": [t.to_dict() for t in self.rejected],
        }

    def to_markdown(self) -> str:
        """Return the ranking for a person to read."""
        lines = ["# Research topics, best first"]
        if not self.journals_checked:
            lines.append("\nNo journal list exists for this field, so journal fit was not checked.")
        if not self.ranked:
            lines.append("\nNo topic passed the checks.")
        for number, item in enumerate(self.ranked, 1):
            lines += [f"\n## {number}. {item.topic.title}", *item.to_lines()]
        if self.rejected:
            lines += [
                "\n## Left out\n",
                *(f"- **{item.topic.title}**: {item.rejected}" for item in self.rejected),
            ]
        return "\n".join(lines) + "\n"


def _key(name: str) -> str:
    """A journal name without the punctuation that sources write differently."""
    return re.sub(r"[^a-z0-9]", "", name.lower().replace("&", "and"))


def _assess(
    topic: Topic, papers: Sequence[Paper], ask: Callable[[str], str]
) -> tuple[dict[str, tuple[int, str]], tuple[str, ...], list[Paper]]:
    """The scores, the risks, and which of *papers* are related. No scores if the call failed."""
    listing = "\n\n".join(
        f"[{n}] {p.title}\n{p.abstract[:_ABSTRACT_CHARS]}" for n, p in enumerate(papers, 1)
    )
    prompt = _ASSESS_PROMPT.format(
        title=topic.title,
        question=topic.question,
        observable=topic.observable,
        prediction=topic.prediction,
        method=topic.method,
        if_confirmed=topic.if_confirmed,
        if_refuted=topic.if_refuted,
        papers=_PAPERS_PROMPT.format(papers=wrap_untrusted(listing, "paper titles and abstracts"))
        if papers
        else "",
    )
    # An empty reply happens, and would throw away a topic that was already paid for.
    payload = ask_json(ask, prompt) or ask_json(ask, prompt)
    scores: dict[str, tuple[int, str]] = {}
    for name in _SCORES:
        entry = payload.get(name)
        if isinstance(entry, dict) and (score := read_number(entry.get("score"), 5)):
            scores[name] = (score, str(entry.get("reason") or "").strip())
    listed = payload.get("related")
    numbers = dict.fromkeys(
        read_number(n, len(papers)) for n in (listed if isinstance(listed, list) else ())
    )
    return (
        scores if len(scores) == len(_SCORES) else {},
        read_strings(payload.get("risks")),
        [papers[n - 1] for n in numbers if n],
    )


def _by_journal(
    papers: Sequence[Paper], journals: Sequence[Journal]
) -> tuple[tuple[Journal, tuple[Paper, ...]], ...]:
    """The journals with enough of *papers*, those with most first."""
    groups = [
        (journal, tuple(p for p in papers if _key(p.venue) == _key(journal.name)))
        for journal in journals
    ]
    fitting = [group for group in groups if len(group[1]) >= _MIN_RELATED]
    return tuple(sorted(fitting, key=lambda group: len(group[1]), reverse=True))


def _within(papers: Sequence[Paper], year_max: int) -> list[Paper]:
    """The papers known to be from *year_max* or earlier. 0 keeps all."""
    return [p for p in papers if not year_max or 0 < p.year <= year_max]


def rank_topics(
    topics: Sequence[Topic],
    *,
    ask: Callable[[str], str],
    search: Callable[[list[str]], list[Paper]],
    search_journals: Callable[..., list[Paper]],
    journals: Sequence[Journal],
    shortlist: Callable[[Claim, list[Paper]], list[Paper]] = first_papers,
    web_check: Callable[[str, Sequence[Claim]], Mapping[int, tuple[Match, ...]]] | None = None,
    year_max: int = 0,
    top: int = 5,
) -> RankingReport:
    """Check each topic for novelty, and rank the new ones by journal fit and score.

    Args:
        topics: The candidate topics.
        ask: Sends a prompt to the model that judges. It should not be the one
            that proposed the topics.
        search: Finds papers on any venue for a list of queries.
        search_journals: Finds recent papers for a query, in the journals whose
            ISSNs are passed as ``issns``.
        journals: The target journals. Empty skips the journal check.
        shortlist: Chooses the papers to judge for a claim.
        web_check: Finds overlaps by web search for a topic and its claims.
        year_max: Ignore papers after this year, and papers without a year. 0 keeps all.
        top: The most topics to keep.

    Returns:
        The topics that passed, and the others with the reason.
    """
    passed: list[RankedTopic] = []
    dropped: list[RankedTopic] = []
    for topic in topics:
        item = _check(topic, ask, search, search_journals, journals, shortlist, web_check, year_max)
        (dropped if item.rejected else passed).append(item)
    # Equal fit and scores: less published overlap first, then more related papers.
    passed.sort(
        key=lambda t: (
            not t.poor_fit,
            t.total,
            t.overlap is Overlap.NONE,
            sum(len(papers) for _, papers in t.journals),
        ),
        reverse=True,
    )
    dropped += [replace(t, rejected=f"ranked below the best {top}") for t in passed[top:]]
    return RankingReport(tuple(passed[:top]), tuple(dropped), bool(journals))


def _check(
    topic: Topic,
    ask: Callable[[str], str],
    search: Callable[[list[str]], list[Paper]],
    search_journals: Callable[..., list[Paper]],
    journals: Sequence[Journal],
    shortlist: Callable[[Claim, list[Paper]], list[Paper]],
    web_check: Callable[[str, Sequence[Claim]], Mapping[int, tuple[Match, ...]]] | None,
    year_max: int,
) -> RankedTopic:
    """One topic with its evidence, and the reason if it fails."""
    novelty = check_novelty(
        topic.title,
        [f"{topic.question} {topic.prediction}"],
        [paper for gap in topic.gaps for paper, _ in gap.quotes],
        ask=ask,
        search=lambda queries: _within(search(queries), year_max),
        shortlist=shortlist,
        web_check=(lambda claims: web_check(topic.title, claims)) if web_check else None,
    )
    item = RankedTopic(topic, novelty)
    if item.overlap is Overlap.FULL:
        return replace(item, rejected="published work already covers it")
    if item.overlap is Overlap.UNKNOWN:
        return replace(item, rejected="its novelty could not be checked")

    found: list[Paper] = []
    if journals:
        issns = [j.issn for j in journals]
        try:
            replies = [search_journals(query, issns=issns) for query in novelty.queries]
            # In turns, so that every query has papers among the first ones.
            found = [p for turn in zip_longest(*replies) for p in turn if p]
        except Exception as exc:  # noqa: BLE001
            logger.warning("Topic ranking: journal search failed: %s", exc)
            return replace(item, rejected="the journal search failed")
    papers = _pool(_within(found, year_max))[:_JUDGED_PAPERS]
    scores, risks, related = _assess(topic, papers, ask)
    fitting = _by_journal(related, journals)
    rejected = "" if scores else "the model returned no usable assessment"
    return RankedTopic(
        topic, novelty, scores, fitting, risks, rejected, poor_fit=bool(journals) and not fitting
    )
