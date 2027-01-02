"""Critics on different models read the whole paper, without seeing each other's comments."""

from __future__ import annotations

import itertools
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


# The paper comes first: providers charge less for a beginning they have seen before.
_PROMPT = """{paper}

{evidence}

You review the research paper above before it goes to a journal. The evidence after it is the
program that was run, its output, the plan and the measured values.

{task}
{settled}
Do not comment on style. It is a good answer that there is nothing to object to: then reply with
an empty list. Give each fault once, at the passage where it matters most.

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

_ERRORS = """Look for errors. Compare the text with the evidence: numbers that differ from the measured
values, statements that differ from what the program does, rules that do not hold in a limit where
the answer is known, citations used for something the source does not say, conclusions that the
results do not carry, and information without which the work cannot be repeated."""

_METHOD = """Another reviewer compares the numbers, the program and the citations with the text. Leave
those alone and judge only whether this study can answer its question. First name for yourself the
main claims of the title, the abstract and the conclusion. Then ask of each one:
- Measure: what does the measured quantity really respond to? What else enters it, and was that
  separated? Is each quantity used for what it is, in the formulas too?
- Explanation: which other cause would give the same result, and which run would tell them apart?
  Is a cause that no run tested stated as more than a guess?
- Range: where should the theory behind the method hold, and was it tested there? Does the result
  stay when a choice of the authors changes, such as a threshold, a start or a grid?
- Numbers of cases: what is independent here, and what is counted more than once?
- Rules: could the rule for a verdict have failed, and could it have decided? What was chosen after
  results had been seen?
- Use: what does the method give that a simpler or a direct calculation does not, and at what cost?

For each fault say which run, calculation or change of wording would remove it. A limitation that
the paper admits is still a fault if the title, the abstract or the conclusion claims more than it
allows; if they do not, leave it out. The kind is almost always "argument"."""

QUESTIONS = (_ERRORS, _METHOD)
"""Asked separately: in the first trial, with one question, few comments were about the method."""


_SETTLED = """
These comments on an earlier version are settled. Repeat one only if the text above still has the
fault, and then say what in the text or the evidence shows it:
{comments}
"""


def convene(
    paper: str, evidence: str, seats: Sequence[Seat], settled: Sequence[Objection] = ()
) -> PanelResult:
    """Every seat's comments, one for each fault. A seat that fails does not stop the others.

    *settled* are comments on an earlier version of the paper that need no repetition.
    """
    comments = "\n".join(f"- {o.status.value}: {o.claim}" for o in settled)
    prompts = [
        _PROMPT.format(
            paper=wrap_untrusted(paper, "paper"),
            evidence=wrap_untrusted(evidence, "evidence"),
            task=task,
            settled=_SETTLED.format(comments=wrap_untrusted(comments, "comments"))
            if settled
            else "",
        )
        for task in QUESTIONS
    ]
    answered: dict[str, str] = {}
    raised: list[Objection] = []
    dropped = 0
    for prompt, seat in itertools.product(prompts, seats):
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
