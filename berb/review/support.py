"""Do the cited works say what the paper cites them for? Judged from the text that is at hand.

Usually that is only an abstract. An abstract that is silent proves nothing, so a fault needs a
contradiction or another subject, and the blind check still has to confirm it with a quote.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from berb.integrity.revision_guard import bracket_cite_keys
from berb.integrity.uncited import split_sentences
from berb.review.objections import EvidenceKind, Objection, ObjectionSeverity, read_objection
from berb.review.panel import Ask
from berb.utils.model_json import ask_json, read_entries, read_number
from berb.utils.sanitize import wrap_untrusted

logger = logging.getLogger(__name__)

_PROMPT = """A paper cites the work below in these sentences:

{sentences}

{source}

Which sentences say something about this work that its text contradicts, or cite it for a subject
it does not deal with? You may have only its abstract. That the text does not mention something is
no fault. Usually there is none: then reply with an empty list.

Reply with JSON only:
{{"faults": [{{"sentence": 1, "claim": "what is wrong", "question": "a neutral question about the
work that its text answers", "if_paper_right": "the answer if the sentence is right",
"if_comment_right": "the answer if you are right"}}]}}"""


def citing_sentences(paper: str) -> dict[str, list[str]]:
    """Each cited key with the sentences that cite it."""
    found: dict[str, list[str]] = {}
    for sentence in split_sentences(paper):
        for key in sorted(bracket_cite_keys(sentence.text)):
            found.setdefault(key, []).append(sentence.text)
    return found


def check_citations(
    paper: str, sources: Mapping[str, str], ask: Ask, *, raised_by: str
) -> list[Objection]:
    """Comments on citations that do not fit their source, one call for each cited work."""
    found: list[Objection] = []
    for key, sentences in citing_sentences(paper).items():
        if not sources.get(key):
            continue
        prompt = _PROMPT.format(
            sentences="\n".join(f"{i}. {text}" for i, text in enumerate(sentences, start=1)),
            source=wrap_untrusted(sources[key], "cited work"),
        )
        for entry in read_entries(ask_json(lambda text: ask(text).text, prompt), "faults"):
            number = read_number(entry.get("sentence"), len(sentences))
            if not number:
                continue
            raw = entry | {
                "passage": sentences[number - 1],
                "kind": EvidenceKind.SOURCE.value,
                "severity": ObjectionSeverity.SERIOUS.value,
                "cite_key": key,
            }
            if (objection := read_objection(raw, paper, raised_by)) is not None:
                found.append(objection)
    return found
