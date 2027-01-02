"""Final text edit at stage 22 with the academic-humanizer skill.

The editing rules are the skill itself, kept unchanged in
``berb/skills/builtin/writing/academic-humanizer/SKILL.md``. This module sends the
paper to the model and decides which edits to accept.

The skill promises that no number, equation or citation changes. A model can break
that promise, so it is enforced here: only prose paragraphs are open to editing
(headings, tables, equations, figures, code, references and the AI-use statement
are not), and an edited paragraph that fails ``rejection_reason`` is dropped and
the original paragraph stays.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from berb.integrity.revision_guard import bracket_cite_keys
from berb.skills.loader import load_skill_from_skillmd

SKILL_PATH: Final = (
    Path(__file__).resolve().parents[1]
    / "skills"
    / "builtin"
    / "writing"
    / "academic-humanizer"
    / "SKILL.md"
)

# Sections whose text is fixed: a bibliography and required statements.
_FIXED_SECTION: Final = re.compile(
    r"^#{1,6}\s+(?:[\dA-Z.]+\s+)?(?:references|bibliography|acknowledge?ments?|funding|"
    r".*\b(?:disclosure|ai[- ]use|use of ai|competing interests?|conflicts? of interest|"
    r"(?:data|code)(?: and (?:data|code))? availability)\b)",
    re.IGNORECASE,
)
_HEADING: Final = re.compile(r"^(#{1,6})\s")
# Lines that are not prose: heading, table, quote, image, comment, rule, LaTeX block command.
_NOT_PROSE: Final = re.compile(
    r"^\s*(?:#|\||>|!\[|<|%|[-*_=]{3,}\s*$|\[\^?[^\]]+\]:|"
    r"\\(?:begin|end|includegraphics|label|caption|title|author|section|subsection)\b)"
)
_LIST_ITEM: Final = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_LIST_MARK: Final = re.compile(r"^\s*(?:(?:[-*+]|\d+[.)])\s+)?")
_MIN_WORDS: Final = 8

_MARK: Final = re.compile(r"^[ \t]*\[\[(P\d+|REPORT)\]\][ \t]*", re.MULTILINE)

_POINTER: Final = re.compile(
    r"\b(Table|Figure|Fig\.|Section|Sec\.|Equation|Eq\.|Appendix)s?[\s~]*\(?([A-Z]?\d+(?:\.\d+)*|[A-Z]\b)",
)
_CITE_KEY: Final = re.compile(r"\b[A-Za-z]+\d{4}\w*")  # compared as citations, not as numbers
_NUMBER: Final = re.compile(r"\d+(?:[.,]\d+)*%?")
_NUMBER_WORD: Final = re.compile(
    r"\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|twenty|thirty|forty|"
    r"fifty|hundred|thousand|million|half|third|quarter|twice|double|(?:two|three|ten)fold|"
    r"tenfold|twofold|threefold)\b",
    re.IGNORECASE,
)
# Math, LaTeX commands, code, links, bold, names with underscores, math signs, Greek letters.
_FIXED_TOKEN: Final = re.compile(
    r"\$\$.+?\$\$|\$[^$\n]+\$|\\\(.+?\\\)|\\[A-Za-z]+(?:\{[^{}]*\})*|`[^`]+`|"
    r"\[[^\]]*\]\([^)]*\)|https?://\S+|\*\*[^*]+\*\*|\b\w+_\w+|[α-ωΑ-Ω∂∇∞≤≥≠≈~<>=±×−^/]"
)
# Words that carry the strength of a claim. Losing a hedge, gaining a strong verb or
# changing a negation alters what the paper says, whatever the wording gains.
_HEDGE: Final = re.compile(
    r"\b(?:suggest\w*|may|might|could|appear(?:s|ed)?|seem(?:s|ed)?|likely|possibl[ey]|"
    r"perhaps|probabl[ey]|hypothesi[sz]e\w*|consistent with|indicat\w+|approximate(?:ly)?|"
    r"roughly|about|undecided|inconclusive|exploratory|preliminary)\b",
    re.IGNORECASE,
)
_STRONG: Final = re.compile(
    r"\b(?:prov(?:e|es|ed|en)|demonstrat\w+|establish\w*|confirm\w*|guarantee\w*|"
    r"significant(?:ly)?|caus(?:e|es|ed)|always|never|all|every)\b",
    re.IGNORECASE,
)
_NEGATION: Final = re.compile(
    r"\b(?:not|no|nor|none|neither|without|cannot|never)\b|n't\b", re.IGNORECASE
)
_NOT_ONLY: Final = re.compile(r"\bnot\s+(?:just|only|merely|simply)\b", re.IGNORECASE)


@dataclass(frozen=True)
class HumanizedPaper:
    """The edited paper, and what was done with every edit the model proposed."""

    text: str
    sent: int = 0
    accepted: tuple[tuple[str, str], ...] = ()
    rejected: tuple[tuple[str, str, str], ...] = ()
    model_report: str = ""
    problem: str = ""


@dataclass
class _Paragraph:
    start: int
    end: int  # exclusive
    lines: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def skill_rules() -> str:
    """The skill's own instructions, without its frontmatter."""
    skill = load_skill_from_skillmd(SKILL_PATH)
    if skill is None:
        raise FileNotFoundError(f"academic-humanizer skill not readable: {SKILL_PATH}")
    return skill.body


def prose_paragraphs(paper: str) -> list[_Paragraph]:
    """The paragraphs and list items of *paper* that the skill may edit."""
    found: list[_Paragraph] = []
    current: _Paragraph | None = None
    fence = math = False
    environments = 0
    fixed_level = 0  # heading level of the fixed section we are in
    for number, line in enumerate(paper.split("\n")):
        stripped = line.strip()
        was_block = fence or math or environments > 0
        if stripped.startswith(("```", "~~~")):
            fence = not fence
            was_block = True
        elif not fence:
            if stripped.count("$$") % 2 or (stripped.startswith(r"\[") != stripped.endswith(r"\]")):
                math = not math
                was_block = True
            begins = len(re.findall(r"\\begin\{", line))
            if begins:
                was_block = True
            environments = max(0, environments + begins - len(re.findall(r"\\end\{", line)))
            heading = _HEADING.match(line)
            if heading and not was_block:
                level = len(heading.group(1))
                if _FIXED_SECTION.match(line):
                    fixed_level = fixed_level or level
                elif fixed_level and level <= fixed_level:
                    fixed_level = 0
        if (
            was_block
            or not stripped
            or fixed_level
            or stripped.startswith(("$$", r"\["))
            or _NOT_PROSE.match(line)
        ):
            current = None
            continue
        if current is None or _LIST_ITEM.match(line):
            current = _Paragraph(number, number)
            found.append(current)
        current.lines.append(line)
        current.end = number + 1
    return [p for p in found if len(p.text.split()) >= _MIN_WORDS]


def _pointers(text: str) -> set[tuple[str, str]]:
    return {(m.group(1).rstrip(".")[:3].lower(), m.group(2)) for m in _POINTER.finditer(text)}


def _count(pattern: re.Pattern[str], text: str) -> int:
    return len(pattern.findall(text))


def rejection_reason(before: str, after: str, paper: str) -> str:
    """Why the edit *before* -> *after* may not be used, or "" if it may.

    Pointers such as "Table 2" may be added when *paper* already has them, because
    the skill asks for evidence pointers. Everything else that is fixed must stay.
    """
    if not after.strip():
        return "empty"
    words = len(before.split())
    if not 0.5 * words <= len(after.split()) <= 1.4 * words + 10:
        return "length changed too much"
    old_pointers, new_pointers = _pointers(before), _pointers(after)
    if not old_pointers <= new_pointers or not new_pointers <= _pointers(paper):
        return "table, figure or section reference changed"
    bare_before, bare_after = (
        _CITE_KEY.sub(" ", _POINTER.sub(" ", text)) for text in (before, after)
    )
    if _NUMBER.findall(bare_before) != _NUMBER.findall(bare_after):
        return "number changed or moved"
    old_words, new_words = (
        Counter(w.lower() for w in _NUMBER_WORD.findall(t)) for t in (bare_before, bare_after)
    )
    if old_words != new_words:
        return "number in words changed"
    if bracket_cite_keys(before) != bracket_cite_keys(after):
        return "citation changed"
    if Counter(_FIXED_TOKEN.findall(before)) != Counter(_FIXED_TOKEN.findall(after)):
        return "equation, symbol, command or link changed"
    if _count(_HEDGE, after) < _count(_HEDGE, before):
        return "hedge removed"
    if _count(_STRONG, after) > _count(_STRONG, before):
        return "claim made stronger"
    if _count(_NEGATION, _NOT_ONLY.sub(" ", before)) != _count(
        _NEGATION, _NOT_ONLY.sub(" ", after)
    ):
        return "negation changed"
    return ""


def _parse_reply(reply: str, *, truncated: bool) -> tuple[dict[str, str], str]:
    """Edited paragraphs by id, and the model's change report."""
    marks = list(_MARK.finditer(reply))
    edits: dict[str, str] = {}
    report = ""
    for i, mark in enumerate(marks):
        last = i + 1 == len(marks)
        if last and truncated:  # cut in the middle
            break
        body = reply[mark.end() : len(reply) if last else marks[i + 1].start()].strip()
        if mark.group(1) == "REPORT":
            report = body
        else:
            edits[mark.group(1)] = " ".join(body.split())
    return edits, report


def humanize_paper(paper: str, ask: Callable[[str], tuple[str, bool]]) -> HumanizedPaper:
    """Edit *paper* with the skill.

    *ask* gets the paper with every editable paragraph marked ``[[P1]]``, ``[[P2]]``...
    and returns the model's reply and whether it was cut at the token limit.
    """
    paragraphs = prose_paragraphs(paper)
    if not paragraphs:
        return HumanizedPaper(paper, problem="no prose to edit")
    lines = paper.split("\n")
    marked = list(lines)
    for i, p in enumerate(paragraphs, 1):
        marked[p.start] = f"[[P{i}]] {marked[p.start]}"
    reply, truncated = ask("\n".join(marked))
    edits, report = _parse_reply(reply, truncated=truncated)

    accepted: list[tuple[str, str]] = []
    rejected: list[tuple[str, str, str]] = []
    for i, p in reversed(list(enumerate(paragraphs, 1))):  # from the end: line numbers hold
        prefix = _LIST_MARK.match(p.lines[0])
        mark = prefix.group(0) if prefix else ""
        before = " ".join(p.text[len(mark) :].split())
        after = edits.get(f"P{i}")
        if after is None:
            continue
        if mark.strip():
            after = _LIST_MARK.sub("", after, count=1)
        if after == before:
            continue
        if reason := rejection_reason(before, after, paper):
            rejected.append((before, after, reason))
            continue
        lines[p.start : p.end] = [mark + after]
        accepted.append((before, after))
    problem = ""
    if truncated:
        problem = "the reply was cut at the token limit; later paragraphs were not edited"
    elif not edits and not report:
        problem = "the reply had no edited paragraphs"
    return HumanizedPaper(
        "\n".join(lines),
        len(paragraphs),
        tuple(reversed(accepted)),
        tuple(reversed(rejected)),
        report,
        problem,
    )


def change_report(result: HumanizedPaper) -> str:
    """The change log the skill asks for, as markdown."""
    parts = [
        "# Final text edit (academic-humanizer skill)",
        f"{result.sent} paragraphs checked, {len(result.accepted)} edited, "
        f"{len(result.rejected)} edits refused because they changed more than the wording.",
    ]
    if result.problem:
        parts.append(f"Problem: {result.problem}.")
    if result.model_report:
        parts += ["## Summary by the model", result.model_report]
    if result.accepted:
        parts.append("## Edits")
        parts += [f"Before: {b}\n\nAfter: {a}\n\n---" for b, a in result.accepted]
    if result.rejected:
        parts.append("## Refused edits (the original text was kept)")
        parts += [f"Reason: {r}\n\nKept: {b}\n\nRefused: {a}\n\n---" for b, a, r in result.rejected]
    return "\n\n".join(parts) + "\n"
