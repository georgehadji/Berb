"""Novelty check: has someone already done what a hypothesis proposes?

Each hypothesis is reduced to one claim and the criteria a paper must meet to
have done it already. A model reads the closest papers and copies the sentence
that proves each criterion; the code checks the quotes and derives the verdict.

Searching with short queries and grading papers per core criterion follow the
``paper-navigator`` skill of EvoSkills (Apache-2.0); no text or code is copied.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from berb.integrity.anchors import normalize_text, quote_in_text
from berb.literature.models import Paper
from berb.literature.search import _deduplicate
from berb.utils.model_json import ask_json, read_entries, read_number, read_strings
from berb.utils.sanitize import wrap_untrusted

logger = logging.getLogger(__name__)

# Six short queries found 8 of 9 known papers where two of 4 to 6 words found 2.
_QUERIES_PER_CLAIM = 6
_MAX_QUERIES = 18
# Results to ask of each source per query.
RESULTS_PER_QUERY = 30
# Papers the model reads per claim, unless the caller chooses them. Keyword order put a
# known overlap at 21 and 33.
JUDGED_PAPERS = 40
_ABSTRACT_CHARS = 2000
# Papers passed on per hypothesis. A criterion that many papers meet matches up to 10.
CLOSEST_PAPERS = 5
# Searches per claim when the search is repeated, the first included.
MAX_ROUNDS = 3
_QUERIES_PER_ROUND = 4


class Overlap(StrEnum):
    """How much of a claim published work already covers."""

    FULL = "full"
    PARTIAL = "partial"
    NONE = "none"
    UNKNOWN = "unknown"  # not checked; never report it as novel


_MEANING = {
    Overlap.FULL: "A published paper already covers every part of this claim.",
    Overlap.PARTIAL: "Published papers cover part of this claim.",
    Overlap.NONE: "None of the papers found covers any part of this claim. "
    "Work that the search missed can still cover it.",
    Overlap.UNKNOWN: "Not checked. Do not describe this claim as novel.",
}


@dataclass(frozen=True)
class Claim:
    """What one hypothesis asserts, and what a paper must show to have done it."""

    text: str
    criteria: tuple[str, ...] = ()
    queries: tuple[str, ...] = ()


@dataclass(frozen=True)
class Match:
    """A paper that covers part of a claim."""

    paper: Paper
    quotes: Mapping[int, str] = field(default_factory=dict)
    """Criterion number, from 1, to the sentence of the paper that proves it."""
    note: str = ""
    """Without quotes: the web search's reason, or how the paper differs from the claim."""


@dataclass(frozen=True)
class NoveltyVerdict:
    """The outcome for one hypothesis, with the closest papers first."""

    claim: Claim
    overlap: Overlap
    matches: tuple[Match, ...] = ()
    replaces: str = ""
    """The claim of the first version, if that was covered and has been revised."""
    closest: tuple[Match, ...] = ()
    """The nearest papers that meet no criterion, with how each differs."""
    searches: int = 1
    """How many searches the verdict rests on."""


def _cite(paper: Paper) -> str:
    source = ", ".join(str(x) for x in (paper.year, paper.venue, paper.url) if x)
    return f"**{paper.title}**" + (f" ({source})" if source else "")


@dataclass(frozen=True)
class NoveltyReport:
    """The verdicts in hypothesis order, and what they are based on."""

    topic: str
    verdicts: tuple[NoveltyVerdict, ...]
    queries: tuple[str, ...] = ()
    papers_found: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Return the report as JSON-ready data."""
        return {
            "topic": self.topic,
            "generated": datetime.now(UTC).isoformat(timespec="seconds"),
            "queries": list(self.queries),
            "papers_found": self.papers_found,
            "hypotheses": [
                {
                    "claim": v.claim.text,
                    "criteria": list(v.claim.criteria),
                    "overlap": v.overlap.value,
                    "replaces": v.replaces,
                    "searches": v.searches,
                    "matches": [
                        {
                            "paper": m.paper.to_dict(),
                            "quotes": {str(n): q for n, q in m.quotes.items()},
                            "note": m.note,
                        }
                        for m in v.matches
                    ],
                    "closest": [{"paper": m.paper.to_dict(), "differs": m.note} for m in v.closest],
                }
                for v in self.verdicts
            ],
        }

    def to_markdown(self) -> str:
        """Return the closest work per hypothesis for a person to read."""
        lines = ["# Closest prior work"]
        for number, verdict in enumerate(self.verdicts, 1):
            lines += [
                f"\n## Hypothesis {number}: {verdict.overlap.value}",
                f"\n{_MEANING[verdict.overlap]}",
                f"\nClaim: {verdict.claim.text}\n",
                *(f"{n}. {c}" for n, c in enumerate(verdict.claim.criteria, 1)),
            ]
            if verdict.replaces:
                lines.append(f"\nRevised, because published work covered: {verdict.replaces}")
            quoted = [m for m in verdict.matches if m.quotes][:CLOSEST_PAPERS]
            for match in [*quoted, *(m for m in verdict.matches if not m.quotes)]:
                paper = match.paper
                lines.append(f"\n- {_cite(paper)}")
                lines += [f'  - Criterion {n}: "{q}"' for n, q in sorted(match.quotes.items())]
                if match.note:
                    lines.append(f"  - Web search: {match.note}")
            if verdict.closest:
                lines.append("\nClosest papers that meet no criterion:")
            for match in verdict.closest:
                lines.append(f"\n- {_cite(match.paper)}\n  - Difference: {match.note}")
        return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Keyword ranking: the order used when no reranker is available
# ---------------------------------------------------------------------------

_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "in",
        "on",
        "of",
        "for",
        "to",
        "with",
        "by",
        "at",
        "from",
        "as",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "will",
        "would",
        "could",
        "should",
        "may",
        "might",
        "can",
        "shall",
        "not",
        "no",
        "nor",
        "so",
        "yet",
        "both",
        "each",
        "every",
        "all",
        "any",
        "few",
        "more",
        "most",
        "other",
        "some",
        "such",
        "than",
        "too",
        "very",
        "just",
        "about",
        "above",
        "after",
        "again",
        "between",
        "into",
        "through",
        "during",
        "before",
        "under",
        "over",
        "using",
        "based",
        "via",
        "toward",
        "towards",
        "new",
        "novel",
        "approach",
        "method",
        "study",
        "research",
        "paper",
        "work",
        "propose",
        "proposed",
        "show",
        "results",
        "performance",
        "evaluation",
    }
)


def _extract_keywords(text: str) -> list[str]:
    """Extract meaningful keywords from text (lowercased, 3+ chars, no stops)."""
    tokens = re.findall(r"[a-zA-Z][a-zA-Z0-9_-]+", text.lower())
    seen: set[str] = set()
    result: list[str] = []
    for t in tokens:
        if t not in _STOP_WORDS and len(t) >= 3 and t not in seen:
            seen.add(t)
            result.append(t)
    return result


def _keyword_coverage(keywords: list[str], paper: Paper) -> float:
    """Share of the claim's *keywords* that the paper's title and abstract contain.

    Not divided by the length of the paper's text: that favours a paper whose
    abstract is missing, which can never yield a quote.
    """
    wanted = set(keywords)
    if not wanted:
        return 0.0
    return len(wanted & set(_extract_keywords(f"{paper.title} {paper.abstract}"))) / len(wanted)


# ---------------------------------------------------------------------------
# Model calls
# ---------------------------------------------------------------------------

_CLAIM_PROMPT = """Research topic: {topic}

Reduce each hypothesis below to its single most important claim, so that we can
check whether someone has already published it.

{hypotheses}

Return ONLY this JSON object, with one entry per hypothesis:
{{"claims": [{{"hypothesis": 1, "claim": "...", "criteria": ["...", "..."], \
"queries": ["...", "...", "..."]}}]}}

Rules:
- "claim": one sentence naming the method, the setting and the expected finding.
- "criteria": 2 to 4 conditions. A paper that meets all of them has already done
  this. Leave out what every paper on the topic shares.
- Each criterion is one condition that a single sentence of an abstract could
  prove. Do not list several datasets, metrics, baselines or settings in one.
- Give the main finding or comparison its own criterion. Word it without the
  setting or the metric, so that a paper that found the same thing in another
  setting, or measured it another way, meets it.
- "queries": {queries} literature searches of 2 to 4 words each, in the terms a paper's
  title would use. A search finds only papers that contain all its words, so never
  put the whole claim in one. Cover separately: the method, the system or setting,
  the effect or finding, the older or broader name of the subject, and other words
  that a neighbouring field uses for the same thing."""

_JUDGE_PROMPT = """Decide which of the papers below have already done this work.

Claim: {claim}

Criteria:
{criteria}

{papers}

Return ONLY this JSON object:
{{"papers": [{{"paper": 1, "quotes": {{"2": "..."}}}}], \
"closest": [{{"paper": 4, "differs": "..."}}]}}

Rules:
- "paper" is the number in square brackets. "quotes" maps the number of each
  criterion the paper meets to the sentence that proves it.
- Copy each quote word for word from that paper's title or abstract. Quotes are
  checked, and a changed quote is discarded.
- A related topic does not meet a criterion. If the text does not say it, leave
  the criterion out.
- List only papers that meet at least one criterion: at most 10, those that meet
  the most criteria first. Return an empty list if there are none.
- "closest": the {closest} papers nearest to the claim that are not in "papers", nearest
  first, even if they are far from it. "differs": one sentence on what the claim adds
  to that paper. Never leave this list empty."""

_FOLLOW_PROMPT = """We check whether someone has already published this claim:

{claim}

These are the closest papers found so far:

{papers}

They were found with these searches:
{queries}

Write up to {count} new literature searches of 2 to 4 words each that could find closer work. Use
the terms of the papers above: their names for the system, the effect and the method, and the words
of the field they come from. A search finds only papers that contain all its words.

Return ONLY this JSON object:
{{"queries": ["...", "..."]}}"""

_WEB_PROMPT = """Research topic: {topic}

Proposed claims:
{claims}

Search for published work that has already done what a claim proposes: the same
idea tested in the same way, not just a similar topic.

Return ONLY this JSON object, nothing else:
{{"overlaps": [{{"claim": 1, "title": "...", "url": "...", "why": "..."}}]}}

Rules:
- List only papers you actually found, with the number of the claim they cover.
- "why": one or two sentences on what the paper did.
- Return an empty list if you found none."""


def _unread_claims(hypotheses: Sequence[str]) -> list[Claim]:
    """Stand-ins without criteria: nothing can be judged against them."""
    return [Claim(" ".join(h.split())[:300]) for h in hypotheses]


def _extract_claims(
    topic: str, hypotheses: Sequence[str], ask: Callable[[str], str]
) -> list[Claim]:
    """One claim per hypothesis; it has no criteria if the model gave none."""
    claims = _unread_claims(hypotheses)
    listing = "\n\n".join(f"### Hypothesis {n}\n{h}" for n, h in enumerate(hypotheses, 1))
    payload = ask_json(
        ask, _CLAIM_PROMPT.format(topic=topic, hypotheses=listing, queries=_QUERIES_PER_CLAIM)
    )
    for entry in read_entries(payload, "claims"):
        number = read_number(entry.get("hypothesis"), len(claims))
        text = str(entry.get("claim") or "").strip()
        if number and text:
            claims[number - 1] = Claim(
                text, read_strings(entry.get("criteria")), read_strings(entry.get("queries"))
            )
    return claims


def quote_in_paper(quote: str, paper: Paper) -> bool:
    """True if *quote* really occurs in the paper's title or abstract."""
    return quote_in_text(quote, f"{paper.title}. {paper.abstract}")


def _verified_quotes(quotes: object, paper: Paper, criteria: int) -> dict[int, str]:
    """The *quotes* that really occur in the paper's title or abstract."""
    if not isinstance(quotes, dict):
        return {}
    verified: dict[int, str] = {}
    for key, quote in quotes.items():
        number = read_number(key, criteria)
        if number and quote_in_paper(str(quote), paper):
            verified[number] = str(quote).strip()
    return verified


def _judge(
    claim: Claim, papers: Sequence[Paper], ask: Callable[[str], str]
) -> tuple[tuple[Match, ...], tuple[Match, ...]] | None:
    """The papers that meet a criterion, best first, and the closest of the others.

    None if nothing was judged. A reply that names no paper at all counts as that: a model
    that did not read the papers answers the same.
    """
    listing = "\n\n".join(
        f"[{n}] {p.title}\n{p.abstract[:_ABSTRACT_CHARS] or '(no abstract)'}"
        for n, p in enumerate(papers, 1)
    )
    payload = ask_json(
        ask,
        _JUDGE_PROMPT.format(
            closest=CLOSEST_PAPERS,
            claim=claim.text,
            criteria="\n".join(f"{n}. {c}" for n, c in enumerate(claim.criteria, 1)),
            papers=wrap_untrusted(listing, "paper titles and abstracts"),
        ),
    )
    if not isinstance(payload.get("papers"), list):
        return None
    matches: list[Match] = []
    for entry in read_entries(payload, "papers"):
        number = read_number(entry.get("paper"), len(papers))
        if not number:
            continue
        paper = papers[number - 1]
        quotes = _verified_quotes(entry.get("quotes"), paper, len(claim.criteria))
        if quotes:
            matches.append(Match(paper, quotes))
    met = {id(m.paper) for m in matches}
    closest: list[Match] = []
    for entry in read_entries(payload, "closest"):
        number = read_number(entry.get("paper"), len(papers))
        if number and id(papers[number - 1]) not in met:
            met.add(id(papers[number - 1]))
            closest.append(Match(papers[number - 1], note=str(entry.get("differs") or "").strip()))
    if not (matches or closest):
        logger.warning("Novelty check: the model named no paper, so nothing counts as judged")
        return None
    return tuple(sorted(matches, key=lambda m: -len(m.quotes))), tuple(closest[:CLOSEST_PAPERS])


def _by_keyword(claim: Claim, papers: Sequence[Paper]) -> list[Paper]:
    keywords = _extract_keywords(claim.text)
    return sorted(papers, key=lambda p: _keyword_coverage(keywords, p), reverse=True)


@dataclass(frozen=True)
class _Judged:
    """What is known about one claim after some searches."""

    matches: tuple[Match, ...]
    closest: tuple[Match, ...]
    searches: int = 1
    queries: tuple[str, ...] = ()
    """Of the later searches."""
    found: int = 0


def _search_again(
    claim: Claim,
    first: _Judged,
    pool: Sequence[Paper],
    *,
    ask: Callable[[str], str],
    search: Callable[[list[str]], list[Paper]],
    shortlist: Callable[[Claim, list[Paper]], list[Paper]],
    rounds: int,
) -> _Judged:
    """Search in the words of the closest papers until no new paper covers a part of the claim.

    The closest papers so far are judged again with the new ones, so the final list is chosen
    among all of them.
    """
    now, known = first, list(pool)
    while now.searches < rounds and not any(
        len(m.quotes) == len(claim.criteria) for m in now.matches
    ):
        near = [m.paper for m in (*now.matches[:CLOSEST_PAPERS], *now.closest)]
        tried = [*claim.queries, *now.queries]
        payload = ask_json(
            ask,
            _FOLLOW_PROMPT.format(
                claim=claim.text,
                papers=wrap_untrusted(
                    "\n\n".join(f"{p.title}\n{p.abstract[:_ABSTRACT_CHARS]}" for p in near),
                    "paper titles and abstracts",
                ),
                queries="\n".join(f"- {q}" for q in tried),
                count=_QUERIES_PER_ROUND,
            ),
        )
        old = {normalize_text(q) for q in tried}
        wanted = [q for q in read_strings(payload.get("queries")) if normalize_text(q) not in old]
        if not wanted:
            break
        queries = wanted[:_QUERIES_PER_ROUND]
        try:
            found = search(queries)
        except Exception:  # noqa: BLE001 - the verdict of the searches so far stands
            logger.warning("Novelty check: a further literature search failed", exc_info=True)
            break
        seen = {normalize_text(p.title) for p in known}
        known_too = _pool([*known, *found])
        new = [p for p in known_too if normalize_text(p.title) not in seen]
        now = replace(
            now,
            searches=now.searches + 1,
            queries=(*now.queries, *queries),
            found=now.found + len(found),
        )
        if not new:
            break
        closest = [m.paper for m in now.closest]
        answer = _judge(claim, [*shortlist(claim, _by_keyword(claim, new)), *closest], ask)
        if answer is None:
            break
        matches = (*now.matches, *answer[0])
        now = replace(
            now,
            matches=tuple(sorted(matches, key=lambda m: -len(m.quotes))),
            closest=answer[1] or now.closest,
        )
        known = known_too
        if not answer[0]:
            break
    return now


def find_web_overlaps(
    topic: str, claims: Sequence[Claim], *, api_key: str = ""
) -> dict[int, tuple[Match, ...]]:
    """Ask Perplexity for papers that already did a claim, by claim index.

    It searches full texts, which the abstracts cannot replace. Empty without
    an API key or when the search fails.
    """
    key = api_key or os.environ.get("PERPLEXITY_API_KEY", "")
    if not key:
        return {}
    from berb.llm.deep_query_client import DeepQueryClient

    def ask(prompt: str) -> str:
        client = DeepQueryClient(api_key=key)
        return client.search(prompt, model="reasoning", max_tokens=2000, temperature=0.1).content

    listing = "\n".join(f"{n}. {c.text}" for n, c in enumerate(claims, 1))
    overlaps: dict[int, tuple[Match, ...]] = {}
    for entry in read_entries(
        ask_json(ask, _WEB_PROMPT.format(topic=topic, claims=listing)), "overlaps"
    ):
        number = read_number(entry.get("claim"), len(claims))
        title = str(entry.get("title") or "").strip()
        if number and title:
            paper = Paper(
                paper_id="", title=title, url=str(entry.get("url") or ""), source="perplexity"
            )
            match = Match(paper, note=str(entry.get("why") or "").strip())
            overlaps[number - 1] = (*overlaps.get(number - 1, ()), match)
    return overlaps


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _overlap(
    claim: Claim, judged: tuple[Match, ...] | None, web: tuple[Match, ...], *, searched: bool
) -> Overlap:
    """The verdict. Only one paper with a quote for every criterion makes it full."""
    if any(len(m.quotes) == len(claim.criteria) for m in judged or ()):
        return Overlap.FULL
    if judged or web:
        return Overlap.PARTIAL
    # Papers collected for the topic alone cannot show that a claim is new.
    return Overlap.NONE if searched and judged is not None else Overlap.UNKNOWN


def _pool(papers: Sequence[Paper]) -> list[Paper]:
    """*papers* without duplicates, preferring the copy that has an abstract."""
    pool = _deduplicate([p for p in papers if p.abstract])
    titles = {normalize_text(p.title) for p in pool}
    return pool + _deduplicate(
        [p for p in papers if not p.abstract and normalize_text(p.title) not in titles]
    )


def first_papers(_claim: Claim, papers: list[Paper]) -> list[Paper]:
    """The shortlist without a model: the first papers of the order given."""
    return papers[:JUDGED_PAPERS]


def check_novelty(
    topic: str,
    hypotheses: Sequence[str],
    seen: Sequence[Paper],
    *,
    ask: Callable[[str], str] | None,
    search: Callable[[list[str]], list[Paper]],
    shortlist: Callable[[Claim, list[Paper]], list[Paper]] = first_papers,
    web_check: Callable[[Sequence[Claim]], Mapping[int, tuple[Match, ...]]] | None = None,
    rounds: int = 1,
) -> NoveltyReport:
    """Check each hypothesis against published work.

    Args:
        topic: Research topic.
        hypotheses: The text of each hypothesis.
        seen: Papers the run has already collected.
        ask: Sends a prompt to a model and returns its reply. None checks nothing.
        search: Finds papers for a list of queries.
        shortlist: Chooses the papers to judge for a claim. It gets all in keyword order.
        web_check: Finds overlaps by web search, by claim index.
        rounds: Most searches per claim. Each after the first starts from the closest papers.

    Returns:
        One verdict per hypothesis. A failed call gives ``unknown``.
    """
    if ask is None:
        return NoveltyReport(
            topic, tuple(NoveltyVerdict(c, Overlap.UNKNOWN) for c in _unread_claims(hypotheses))
        )

    claims = _extract_claims(topic, hypotheses, ask)
    # One query per claim before any claim gets its second.
    turns = range(_QUERIES_PER_CLAIM)
    queries = [c.queries[i] for i in turns for c in claims if i < len(c.queries)][:_MAX_QUERIES]
    found: list[Paper] = []
    if queries:
        try:
            found = search(queries)
        except Exception:  # noqa: BLE001
            logger.warning("Novelty check: literature search failed", exc_info=True)
    pool = _pool([*seen, *found])
    web = web_check(claims) if web_check else {}

    total = len(found)
    verdicts: list[NoveltyVerdict] = []
    for index, claim in enumerate(claims):
        judged: _Judged | None = None
        # One criterion is too little to call a claim covered.
        if len(claim.criteria) > 1 and pool:
            if answer := _judge(claim, shortlist(claim, _by_keyword(claim, pool)), ask):
                judged = _search_again(
                    claim,
                    _Judged(*answer),
                    pool,
                    ask=ask,
                    search=search,
                    shortlist=shortlist,
                    rounds=min(rounds, MAX_ROUNDS),
                )
        from_web = web.get(index, ())
        searched = bool(found) or bool(judged and judged.found)
        overlap = _overlap(claim, judged.matches if judged else None, from_web, searched=searched)
        verdicts.append(
            NoveltyVerdict(
                claim,
                overlap,
                (*(judged.matches if judged else ()), *from_web),
                closest=judged.closest if judged else (),
                searches=judged.searches if judged else 1,
            )
        )
        if judged:
            queries += judged.queries
            total += judged.found
    return NoveltyReport(topic, tuple(verdicts), tuple(queries), total)


def revise_covered(
    report: NoveltyReport,
    hypotheses: Sequence[str],
    *,
    revise: Callable[[str, NoveltyVerdict], str],
    check: Callable[[list[str], list[Paper]], NoveltyReport],
) -> tuple[NoveltyReport, list[str]]:
    """Give each fully covered hypothesis one chance to differ from published work.

    A revision is kept only if a second check finds less overlap. Otherwise the
    original stays, with its verdict.

    Args:
        report: The first check of *hypotheses*.
        hypotheses: The text of each hypothesis.
        revise: Rewrites a covered hypothesis. The same text means it could not.
        check: Checks new texts; its second argument is the papers already found.
    """
    texts, verdicts = list(hypotheses), list(report.verdicts)
    revised = {
        i: text
        for i, verdict in enumerate(verdicts)
        if verdict.overlap is Overlap.FULL and (text := revise(texts[i], verdict)) != texts[i]
    }
    if not revised:
        return report, texts
    # A new search need not find the covering paper again.
    second = check(list(revised.values()), [m.paper for v in verdicts for m in v.matches])
    for i, verdict in zip(revised, second.verdicts, strict=True):
        if verdict.overlap in (Overlap.PARTIAL, Overlap.NONE):
            texts[i] = revised[i]
            verdicts[i] = replace(verdict, replaces=verdicts[i].claim.text)
    return (
        replace(
            report,
            verdicts=tuple(verdicts),
            queries=(*report.queries, *second.queries),
            papers_found=report.papers_found + second.papers_found,
        ),
        texts,
    )
