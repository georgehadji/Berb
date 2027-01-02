"""Critics on different models read the whole paper, without seeing each other's comments."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from berb.llm.cross_model import provider_family
from berb.review.objections import Objection, merged, read_objection
from berb.utils.model_json import ask_json, read_entries
from berb.utils.sanitize import wrap_untrusted

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Reply:
    text: str
    model: str
    """The model that really answered."""


Ask = Callable[[str], Reply]


@dataclass(frozen=True)
class Seat:
    name: str
    ask: Ask


@dataclass(frozen=True)
class PanelResult:
    objections: tuple[Objection, ...]
    answered: dict[str, str]
    """Seat name to the model that answered. A seat without a usable reply is missing."""

    dropped: int = 0
    """Comments without a real passage of the paper or a question."""

    @property
    def vendors(self) -> frozenset[str]:
        """Two seats answered by one vendor are one opinion."""
        return frozenset(provider_family(model) for model in self.answered.values())


_PROMPT = """You review a research paper before it goes to a journal. Read all of it and compare it
with the evidence: the program that was run, its output, the plan and the measured values.

Look for what is wrong or missing: numbers that differ from the measured values, statements that
differ from what the program does, conclusions that the results do not carry, rules that do not
hold in a limit where the answer is known, cases treated as independent that are not, another
explanation that was not excluded, a missing test without which the main claim stands on nothing,
citations used for something the source does not say, and information without which the work cannot
be repeated. Do not comment on style. It is a good answer that there is nothing to object to:
then reply with an empty list. Give each fault once, at the passage where it matters most.

{paper}

{evidence}

Reply with JSON only:
{{"objections": [{{
  "passage": "one or two sentences copied exactly from the paper",
  "claim": "what is wrong with it, and why",
  "severity": "serious if a result, a method or a conclusion could be wrong, else minor",
  "kind": "number: the measured values decide it. program: the program decides it. source: the
    cited work decides it. argument: reasoning about the paper decides it",
  "question": "a neutral question that the evidence answers. It does not say what the paper or you
    think",
  "if_paper_right": "the answer to the question if the paper is right",
  "if_comment_right": "the answer to the question if you are right",
  "measurement": {{"stated": "the number, copied from the passage", "operation": "value,
    difference (a - b), ratio (a / b) or percent (100 (a - b) / b)", "quantity": "name of the
    measured quantity", "conditions": ["a", "b"]}},
  "cite_key": "key of the cited work"}}]}}
"measurement" only for kind number, with names exactly as in the evidence; "cite_key" only for kind
source."""


def convene(paper: str, evidence: str, seats: Sequence[Seat]) -> PanelResult:
    """Every seat's comments, one for each fault. A seat that fails does not stop the others."""
    prompt = _PROMPT.format(
        paper=wrap_untrusted(paper, "paper"), evidence=wrap_untrusted(evidence, "evidence")
    )
    answered: dict[str, str] = {}
    raised: list[Objection] = []
    dropped = 0
    for seat in seats:
        models: list[str] = []

        def text(question: str, seat: Seat = seat, models: list[str] = models) -> str:
            reply = seat.ask(question)
            models.append(reply.model)
            return reply.text

        payload = ask_json(text, prompt)
        if "objections" not in payload:
            logger.warning("Review: no usable answer from %s", seat.name)
            continue
        answered[seat.name] = models[-1]
        entries = read_entries(payload, "objections")
        found = [o for e in entries if (o := read_objection(e, paper, seat.name)) is not None]
        dropped += len(entries) - len(found)
        raised += found
    return PanelResult(tuple(merged(raised)), answered, dropped)
