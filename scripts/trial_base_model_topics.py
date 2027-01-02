"""Trial: do topics from a base model's invented abstracts beat the reasoning model's own?

A base model (River-1 Base) only continues text. It is shown real abstracts and writes
more of them. The reasoning model turns the best drafts into topics. It also proposes as
many topics without drafts, as Berb does today.

    python scripts/trial_base_model_topics.py --config run.yaml --output trial --max-cost 3

It calls paid models under the limit of ``backtest_topics.Models``, and a second run with the
same --output continues without paying again. blind.md holds all topics in mixed order, to be
rated from 1 to 10. key.json says which is which: do not open it before rating. The novelty
checks come last, in turns between the two sources, until the limit is near.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import urllib.request
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from difflib import SequenceMatcher
from itertools import chain, zip_longest
from pathlib import Path
from typing import Any

from backtest_topics import Models, _load, _overlap, _save, check

from berb.config import RCConfig
from berb.literature.models import Paper
from berb.literature.search import search_papers
from berb.llm.cost_tracker import get_cost_tracker
from berb.trends.topic_finder import _FIELDS, _RULES, _topic, free_topics
from berb.utils.model_json import ask_json, read_entries, read_number
from berb.utils.sanitize import wrap_untrusted

MODEL = "river/river-1-base"
# Dollars per million tokens, https://openrouter.ai/river/river-1-base, read 2027-01-02.
# Used only if a reply does not report its cost.
PRICE_IN, PRICE_OUT = 0.50, 2.50
MAX_DRAFT_TOKENS = 600
SHOWN = 6
"""Real abstracts in front of each draft."""
BATCH = 8
SEPARATOR = "\n\n###\n\n"

# Maps first: George's priority of 2027-01-02.
FIELDS = (
    "Chirikov standard map chaos transport",
    "area-preserving maps stickiness cantori",
    "symplectic maps four dimensions Arnold diffusion",
    "weak chaos conservative maps statistics",
    "chaos indicators Hamiltonian systems maps",
    "symplectic map asteroid resonance diffusion",
    "machine learning chaos detection Hamiltonian maps",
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


@dataclass(frozen=True)
class Draft:
    title: str
    abstract: str


def draft_prompt(papers: Sequence[Paper], year: int) -> str:
    """Real papers as a list of records, ending where the next one begins."""
    records = [
        f"Title: {p.title}\nYear: {year}\nAbstract: {' '.join(p.abstract.split())[:2000]}"
        for p in papers
    ]
    return SEPARATOR.join([*records, "Title:"])


def read_draft(text: str, shown: Sequence[str]) -> Draft | None:
    """The draft, or None if it is incomplete or repeats a title in *shown*."""
    match = re.match(r"\s*(.+?)\s*\n(?:Year:[^\n]*\n)?\s*Abstract:\s*(.+)", text, re.S)
    if not match:
        return None
    title, abstract = match[1], " ".join(match[2].split())
    if "\n" in title or len(abstract) < 300:
        return None
    if any(SequenceMatcher(None, title.lower(), s.lower()).ratio() > 0.8 for s in shown):
        return None
    return Draft(title, abstract)


def complete(config: RCConfig, prompt: str, seed: int) -> tuple[str, str]:
    """The model's continuation of *prompt* and why it stopped. Records the cost."""
    body = {
        "model": MODEL,
        "prompt": prompt,
        "max_tokens": MAX_DRAFT_TOKENS,
        "temperature": 1.0,
        "stop": ["###"],
        "seed": seed,
        "usage": {"include": True},
    }
    request = urllib.request.Request(
        f"{config.llm.base_url.rstrip('/')}/completions",
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {config.llm.get_api_key()}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=180) as response:
        data = json.loads(response.read())
    usage = data.get("usage") or {}
    tokens_in = int(usage.get("prompt_tokens") or len(prompt) // 3)
    tokens_out = int(usage.get("completion_tokens") or MAX_DRAFT_TOKENS)
    listed = (tokens_in * PRICE_IN + tokens_out * PRICE_OUT) / 1e6
    get_cost_tracker().record_from_llm_response(
        MODEL, tokens_in, tokens_out, reported_cost=float(usage.get("cost") or 0) or listed
    )
    choice = data["choices"][0]
    return str(choice.get("text") or ""), str(choice.get("finish_reason") or "")


def write_drafts(
    config: RCConfig, models: Models, papers: Sequence[Paper], count: int, out: Path
) -> list[Draft]:
    """Ask for *count* drafts and keep the complete, new ones."""
    path = out / "drafts.json"
    state: dict[str, Any] = _load(path, {"asked": 0, "failed": 0, "drafts": []})
    shown = [p.title for p in papers]

    def one(number: int) -> Draft | None:
        sample = random.Random(number).sample(list(papers), min(SHOWN, len(papers)))
        text, reason = complete(config, draft_prompt(sample, date.today().year), number)
        return None if reason == "length" else read_draft(text, shown)

    with ThreadPoolExecutor(BATCH) as pool:
        while state["asked"] < count:
            models._check_budget()
            numbers = range(state["asked"], min(state["asked"] + BATCH, count))
            jobs = [pool.submit(one, n) for n in numbers]
            failures = 0
            for job in jobs:
                try:
                    draft = job.result()
                except Exception as exc:  # noqa: BLE001
                    print(f"Draft failed: {exc}", file=sys.stderr)
                    failures += 1
                    continue
                if draft:
                    state["drafts"].append({"title": draft.title, "abstract": draft.abstract})
            if failures == len(jobs):
                raise SystemExit("Stopped: every request of a batch failed.")
            state["asked"] += len(jobs)
            state["failed"] += failures
            _save(path, state)
            _save(out / "cost.json", {"usd": models.spent})
    # Two drafts of one title are one idea.
    return list({d["title"].lower(): Draft(**d) for d in state["drafts"]}.values())


def topics_from_drafts(
    fields: Sequence[str], drafts: Sequence[Draft], propose: Any, count: int, max_hours: float
) -> list[dict[str, Any]]:
    """Topics that name the drafts they come from."""
    listing = "\n\n".join(f"[{n}] {d.title}\n{d.abstract}" for n, d in enumerate(drafts, 1))
    prompt = _DRAFT_PROMPT.format(
        fields=", ".join(fields),
        total=len(drafts),
        count=count,
        max_hours=max_hours,
        drafts=wrap_untrusted(listing, "invented abstracts"),
    )
    topics = []
    for entry in read_entries(ask_json(propose, prompt), "topics"):
        listed = entry.get("drafts")
        numbers = [read_number(n, len(drafts)) for n in listed] if isinstance(listed, list) else []
        topic = _topic(entry, (), max_hours)
        if topic and any(numbers):
            sources = [drafts[n - 1].title for n in dict.fromkeys(numbers) if n]
            topics.append({**topic.to_dict(), "drafts": sources})
    return topics[:count]


def _blind(rows: Sequence[dict[str, Any]], out: Path, seed: int) -> None:
    """The mixed list for the rater, and the key in a separate file."""
    order = list(range(len(rows)))
    random.Random(seed).shuffle(order)
    _save(out / "key.json", [rows[i]["origin"] for i in order])
    lines = [
        "# Topics to rate from 1 to 10",
        "\n10 = I would start this study now. 1 = not worth doing.",
    ]
    for number, index in enumerate(order, 1):
        t = rows[index]["topic"]
        lines += [
            f"\n## {number}. {t['title']}\n",
            t["question"],
            f"\n- Measured quantity: {t['observable']}",
            f"- Prediction: {t['prediction']}",
            f"- Method: {t['method']}",
            f"- If confirmed: {t['if_confirmed']}",
            f"- If refuted: {t['if_refuted']}",
        ]
    (out / "blind.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _propose(config: RCConfig, models: Models, args: argparse.Namespace, out: Path) -> None:
    """Write both sets of topics to topics.json."""
    found = [
        search_papers(
            field, limit=20, year_min=date.today().year - 3, s2_api_key=config.llm.s2_api_key
        )
        for field in args.fields
    ]
    papers = list({p.title.lower(): p for f in found for p in f if len(p.abstract) > 400}.values())
    if len(papers) < 2 * SHOWN:
        raise SystemExit(f"Only {len(papers)} papers with an abstract: too few to show.")
    drafts = write_drafts(config, models, papers, args.drafts, out)
    print(f"{len(papers)} papers, {len(drafts)} usable drafts, ${models.spent:.2f} spent")
    if not drafts:
        raise SystemExit("No usable draft.")
    ask = models.asker("reasoning")
    new = topics_from_drafts(args.fields, drafts, ask, args.count, args.max_hours)
    if not new:
        raise SystemExit("No topic from the drafts, so the second paid call was not made.")
    own = [
        t.to_dict()
        for t in free_topics(args.fields, ask, count=args.count, max_hours=args.max_hours)
    ]
    print(f"{len(new)} topics from drafts, {len(own)} from the reasoning model alone")
    if not own:
        raise SystemExit("No topic from the reasoning model alone: nothing to compare.")
    rows = [
        [{"origin": origin, "topic": t} for t in topics]
        for origin, topics in (("drafts", new), ("own", own))
    ]
    _save(out / "topics.json", [r for r in chain.from_iterable(zip_longest(*rows)) if r])


def main(argv: list[str] | None = None) -> int:
    """Run the trial and write its files."""
    parser = argparse.ArgumentParser(description="Trial of a base model for topics (paid calls)")
    parser.add_argument("--config", "-c", required=True)
    parser.add_argument("--output", "-o", required=True)
    parser.add_argument("--max-cost", type=float, required=True, help="Dollars, all runs together")
    parser.add_argument("--drafts", type=int, default=200)
    parser.add_argument("--count", type=int, default=6, help="Topics from each source")
    parser.add_argument("--max-hours", type=float, default=24)
    parser.add_argument("--fields", nargs="+", default=list(FIELDS))
    args = parser.parse_args(argv)

    config = RCConfig.load(Path(args.config), check_paths=False)
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    models = Models(config, out, args.max_cost)

    if not (out / "topics.json").exists():
        _propose(config, models, args, out)
    rows = _load(out / "topics.json", [])
    if not (out / "blind.md").exists():
        _blind(rows, out, seed=len(rows))
        print(f"Topics to rate: {out / 'blind.md'}")

    novelty = _load(out / "novelty.json", [])
    for row in rows[len(novelty) :]:
        t = row["topic"]
        report = check(models, config, t["title"], f"{t['question']} {t['prediction']}")
        novelty.append({"origin": row["origin"], "title": t["title"], "overlap": _overlap(report)})
        novelty[-1]["report"] = report.to_dict()
        _save(out / "novelty.json", novelty)
    print(f"Spent ${models.spent:.2f} of ${args.max_cost:.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
