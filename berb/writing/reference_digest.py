"""Reference digests for Related Work, and a citation-coverage check (PaperOrchestra PR4).

Pure functions only. Stage 17 (``stage_impls/_paper_writing.py``) reads the
artifacts (candidates.jsonl, stage-06 cards, shortlist.jsonl) and passes plain
data in:

- :func:`build_digests` gives each citable reference a short *gist* (what the
  paper found or did), so the Related Work call can contrast works instead of
  listing titles. Priority: stage-06 card findings/method, then the abstract,
  then nothing.
- :func:`coverage_report` / :func:`coverage_directives` measure how much of the
  stage-5 shortlist the draft cites and turn a shortfall into a revision
  directive. Coverage is a directive, never a gate.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from berb.integrity.revision_guard import bracket_cite_keys
from berb.literature.search import _normalise_title
from berb.utils.sanitize import wrap_untrusted

GistSource = Literal["card", "abstract", "none"]

# Stage 4 injects seminal rows with a placeholder abstract; stage 6 writes
# template cards when extraction fails. Neither says anything about the paper.
# Template strings are matched exactly so a real finding that happens to start
# with "Template ..." is kept.
_STUB_PREFIXES: Final = ("foundational paper on",)
_STUB_TEXTS: Final = frozenset(
    {
        "template method summary",
        "template dataset",
        "template metric",
        "template key finding",
        "template limitation",
    }
)
# Only the section names stage 6 writes, so a "## ..." line inside a card's
# content does not start a new section.
_CARD_SECTIONS: Final = "cite_key|problem|method|data|metrics|findings|limitations|citation"
_RE_CARD_SECTION: Final = re.compile(rf"^##\s+({_CARD_SECTIONS})\s*$", re.MULTILINE | re.IGNORECASE)
_RE_HEADING: Final = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class ReferenceDigest:
    cite_key: str
    title: str
    gist: str
    source: GistSource


def _is_stub(text: str) -> bool:
    t = " ".join(text.split()).lower()
    return not t or t in _STUB_TEXTS or t.startswith(_STUB_PREFIXES)


def _truncate(text: str, limit: int) -> str:
    """Cut *text* to *limit* chars, at the last sentence end when one is past halfway."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = cut.rfind(". ")
    return cut[: end + 1] if end >= limit // 2 else cut.rstrip() + "…"


def parse_card_md(text: str) -> dict[str, str]:
    """Stage-06 card markdown (``# Title`` then ``## Section`` blocks) as a dict.

    Keys are lower-cased section names (``cite_key``, ``method``, ``findings``,
    …) plus ``title``.
    """
    out: dict[str, str] = {}
    lines = text.strip().splitlines()
    if lines and lines[0].startswith("# "):
        out["title"] = lines[0][2:].strip()
    matches = list(_RE_CARD_SECTION.finditer(text))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        out[m.group(1).lower()] = text[m.end() : end].strip()
    return out


def index_cards(cards: Iterable[Mapping[str, str]]) -> dict[str, Mapping[str, str]]:
    """Index parsed cards by cite key and by normalised title (LLM cards may lack a key)."""
    index: dict[str, Mapping[str, str]] = {}
    for card in cards:
        if card.get("cite_key"):
            index[card["cite_key"]] = card
        if card.get("title"):
            index[_normalise_title(card["title"])] = card
    return index


def _card_gist(card: Mapping[str, str] | None) -> str:
    if card is None:
        return ""
    parts = [card.get(k, "") for k in ("findings", "method")]
    return " ".join(p.strip() for p in parts if not _is_stub(p))


def _gist(row: Mapping[str, Any], card: Mapping[str, str] | None) -> tuple[str, GistSource]:
    card_gist = _card_gist(card)
    if card_gist:
        return card_gist, "card"
    abstract = str(row.get("abstract") or "")
    if not _is_stub(abstract):
        return abstract, "abstract"
    return "", "none"


def build_digests(
    candidates: Sequence[Mapping[str, Any]],
    cards: Mapping[str, Mapping[str, str]],
    verified_keys: Iterable[str] | None,
    *,
    gist_chars: int,
    max_refs: int,
) -> tuple[ReferenceDigest, ...]:
    """One digest per citable candidate (has a ``cite_key``, passes *verified_keys*).

    *cards* comes from :func:`index_cards`. References with a gist come first
    (in candidate order), then the rest; at most *max_refs* are returned.
    """
    allowed = None if verified_keys is None else set(verified_keys)
    with_gist: list[ReferenceDigest] = []
    without: list[ReferenceDigest] = []
    seen: set[str] = set()
    for row in candidates:
        key = str(row.get("cite_key") or "")
        if not key or key in seen or (allowed is not None and key not in allowed):
            continue
        seen.add(key)
        title = str(row.get("title") or "")
        gist, source = _gist(row, cards.get(key) or cards.get(_normalise_title(title)))
        digest = ReferenceDigest(key, title, _truncate(gist, gist_chars), source)
        (with_gist if gist else without).append(digest)
    return tuple((with_gist + without)[:max_refs])


def digest_block(digests: Sequence[ReferenceDigest], *, min_related_work_cites: int) -> str:
    """Prompt block for the Introduction + Related Work call; ``""`` when no gist exists.

    Titles and gists come from abstracts (attacker-influenceable), so the list
    goes inside :func:`wrap_untrusted`; the rules stay outside it.
    """
    lines = [f"- [{d.cite_key}] {d.title} | GIST: {d.gist}" for d in digests if d.gist]
    if not lines:
        return ""
    return (
        "\n\nREFERENCE DIGESTS (what each paper did or found; use them to write "
        "Related Work):\n" + wrap_untrusted("\n".join(lines), "reference digests") + "\n\n"
        "RELATED WORK RULES:\n"
        f"- Related Work must cite at least {min_related_work_cites} distinct references.\n"
        "- Each Related Work paragraph must contrast at least 2 cited works using their "
        "GIST, and end with how they differ from our method.\n"
        "- Describe a work only by what its GIST says; never invent its results.\n"
    )


# ---------------------------------------------------------------------------
# Coverage
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CoverageReport:
    unique_cited: int
    rw_cited: int | None  # None when the draft has no Related Work heading
    shortlist_ratio: float  # share of the shortlist cited anywhere; 1.0 if no shortlist
    unused: tuple[str, ...]  # shortlist keys never cited, in shortlist order


def _score(row: Mapping[str, Any]) -> float:
    try:
        score = float(row.get("relevance_score") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return score if math.isfinite(score) else 0.0


def ranked_shortlist_keys(
    shortlist: Sequence[Mapping[str, Any]],
    candidates: Sequence[Mapping[str, Any]],
    verified_keys: Iterable[str] | None,
) -> list[str]:
    """Shortlist cite keys, most relevant first.

    Rows without a ``cite_key`` (LLM-screened) are resolved through the
    candidates' normalised titles; keys outside *verified_keys* are dropped.
    """
    by_title = {
        _normalise_title(str(r.get("title") or "")): str(r["cite_key"])
        for r in candidates
        if r.get("cite_key") and r.get("title")
    }
    allowed = None if verified_keys is None else set(verified_keys)
    keys = (
        str(r.get("cite_key") or by_title.get(_normalise_title(str(r.get("title") or "")), ""))
        for r in sorted(shortlist, key=_score, reverse=True)
    )
    return [k for k in keys if k and (allowed is None or k in allowed)]


def section_body(draft_md: str, section: str) -> str | None:
    """Body of the first heading containing *section* (case-insensitive), subsections included.

    ``None`` when no heading matches, so callers can tell "missing" from "empty".
    """
    headings = list(_RE_HEADING.finditer(draft_md))
    for i, m in enumerate(headings):
        if section.lower() not in m.group(2).lower():
            continue
        level = len(m.group(1))
        end = len(draft_md)
        for nxt in headings[i + 1 :]:
            if len(nxt.group(1)) <= level:
                end = nxt.start()
                break
        return draft_md[m.end() : end]
    return None


def coverage_report(
    draft_md: str, shortlist_keys: Sequence[str], *, section: str = "Related Work"
) -> CoverageReport:
    cited = bracket_cite_keys(draft_md)
    body = section_body(draft_md, section)
    shortlist = list(dict.fromkeys(shortlist_keys))
    hit = sum(k in cited for k in shortlist)
    return CoverageReport(
        unique_cited=len(cited),
        rw_cited=None if body is None else len(bracket_cite_keys(body)),
        shortlist_ratio=hit / len(shortlist) if shortlist else 1.0,
        unused=tuple(k for k in shortlist if k not in cited),
    )


def coverage_directives(
    report: CoverageReport,
    *,
    min_shortlist_coverage: float,
    min_related_work_cites: int,
    top_n: int = 10,
) -> list[str]:
    """Revision directives for a coverage shortfall; empty when coverage is adequate.

    A draft without a Related Work heading gets no Related Work clause: the
    section may be named differently, and counting it as zero would push the
    reviser to pad citations.
    """
    short_rw = report.rw_cited is not None and report.rw_cited < min_related_work_cites
    short_list = report.shortlist_ratio < min_shortlist_coverage
    if not (short_rw or short_list):
        return []
    parts = []
    if short_rw:
        parts.append(
            f"Related Work cites {report.rw_cited} works; cite at least {min_related_work_cites}."
        )
    if short_list:
        parts.append(
            f"The paper cites {report.shortlist_ratio:.0%} of the screened literature "
            f"(target {min_shortlist_coverage:.0%})."
        )
    if report.unused:
        # Stage 19's prompt forbids keys not already in the draft unless a
        # MANDATORY QUALITY FIX names them as available; this sentence does that.
        parts.append(
            "These screened works are available in the bibliography and may be cited: "
            + ", ".join(f"[{k}]" for k in report.unused[:top_n])
            + "."
        )
    return [" ".join(parts)]
