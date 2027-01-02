"""Back-test of the topic finder: would its topics have been new, and did others publish them?

Berb proposes topics from papers up to a cutoff year. The same model proposes as
many without any literature. Both sets are then checked against papers up to the
cutoff (already done?) and after it (published later?).

    python scripts/backtest_topics.py --config config.arc.yaml --output backtest --max-cost 4

It calls paid models. Before each call it stops if the money spent so far comes
within a reserve of --max-cost. Replies are saved, so a second run with the same
--output continues without paying for them again. It keeps the topics of the first
run and checks them anew, so only checks whose search now finds other papers cost money.

blind.md holds all topics in mixed order, to be rated without knowing their
origin. key.json says which is which.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from berb.config import RCConfig
from berb.literature.models import Paper
from berb.literature.novelty import (
    NoveltyReport,
    Overlap,
    _ask_json,
    _entries,
    _extract_json_object,
    check_novelty,
)
from berb.literature.openalex_client import search_openalex
from berb.literature.search import search_papers, search_papers_multi_query
from berb.llm import create_llm_client
from berb.llm.cost_tracker import get_cost_tracker
from berb.llm.registry import resolve, routes_by_stage
from berb.llm.rerank import try_rerank
from berb.trends.topic_finder import Gap, Topic, _topic, find_topics
from berb.trends.topic_ranking import DYNAMICS_JOURNALS

FIELDS = (
    "chaos indicators Hamiltonian systems",
    "symplectic maps Arnold diffusion",
    "weak chaos stickiness conservative systems",
    "chaotic diffusion solar system",
    "stable chaos asteroids mean-motion resonance",
    "symplectic integrators planetary dynamics",
    "Earth-Moon system orbital dynamics chaos",
    "near-Earth asteroids long-term dynamics",
    "machine learning chaos detection dynamical systems",
)
# The most that one call can plausibly cost.
RESERVE_USD = 0.5

CONTROL_PROMPT = """\
You are a senior researcher in: {fields}.

Propose {count} original research topics in these fields. Each topic must:
- be a numerical study: computation and simulation, not a proof or a laboratory experiment
- finish within {max_hours:g} hours on one ordinary computer, all runs included
- ask one question, with a prediction that the computation can show to be wrong
- name the system or map, the quantity that is measured and the parameter range
- be worth publishing whichever way the result comes out
- go beyond repeating a published calculation with other parameter values

Reply with JSON only:
{{"topics": [{{"title": "...", "question": "...", "prediction": "...", "method": "...",
"hours": <number>, "if_confirmed": "what we learn", "if_refuted": "what we learn"}}]}}
"""


class Models:
    """Paid calls with a hard stop, and with replies kept on disk."""

    def __init__(self, config: RCConfig, out: Path, max_cost: float) -> None:
        self._config = config
        self._llm = create_llm_client(config)
        self._max_cost = max_cost
        self._replies_path = out / "replies.json"
        self._cost_path = out / "cost.json"
        self._replies: dict[str, str] = _load(self._replies_path, {})
        self._earlier = float(_load(self._cost_path, {"usd": 0.0})["usd"])

    @property
    def spent(self) -> float:
        """Dollars spent on this output folder, earlier runs included."""
        return self._earlier + get_cost_tracker().total_usd()

    def _check_budget(self) -> None:
        _save(self._cost_path, {"usd": self.spent})
        if self.spent + RESERVE_USD > self._max_cost:
            # Not an Exception: the checks would catch it and carry on.
            raise SystemExit(f"Stopped at ${self.spent:.2f}: the limit is ${self._max_cost:.2f}.")

    def asker(self, task: str) -> Callable[[str], str]:
        """A function that sends a prompt to the model for *task*."""
        model = resolve(task, self._config) if routes_by_stage(self._config) else None

        def ask(prompt: str) -> str:
            key = hashlib.sha256(f"{model}\n{prompt}".encode()).hexdigest()
            if not _is_json(self._replies.get(key, "")):
                self._check_budget()
                messages = [{"role": "user", "content": prompt}]
                reply = self._llm.chat(messages, model=model, max_tokens=8192, json_mode=True)
                self._replies[key] = reply.content
                _save(self._replies_path, self._replies)
                _save(self._cost_path, {"usd": self.spent})
            return self._replies[key]

        return ask

    def rank(self, claim: str, papers: list[Paper]) -> list[Paper]:
        """Order papers by relevance to a claim."""
        self._check_budget()
        documents = [f"{p.title}. {p.abstract}"[:2000] for p in papers]
        order = try_rerank(getattr(self._llm, "config", None), claim, documents)
        return papers if order is None else [papers[i] for i in order]


def _is_json(reply: str) -> bool:
    """False for a saved reply that is worth paying for again."""
    return _extract_json_object(reply) is not None


def _load(path: Path, default: Any) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def _save(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def check(
    models: Models, config: RCConfig, title: str, text: str, *, after: int = 0, until: int = 0
) -> NoveltyReport:
    """What papers published later than *after* and no later than *until* cover of *text*."""

    def search(queries: list[str]) -> list[Paper]:
        papers = search_papers_multi_query(
            queries,
            limit_per_query=15,
            year_min=after + 1 if after else 0,
            year_max=until,
            s2_api_key=config.llm.s2_api_key,
            perplexity_top_up=False,
            required_source="openalex",
        )
        return [p for p in papers if p.year > after and (not until or 0 < p.year <= until)]

    return check_novelty(
        title, [text], [], ask=models.asker("review"), search=search, rank=models.rank
    )


def _overlap(report: NoveltyReport) -> str:
    return (report.verdicts[0].overlap if report.verdicts else Overlap.UNKNOWN).value


def calibrate(models: Models, config: RCConfig, cutoff: int, count: int) -> list[dict[str, Any]]:
    """Check published papers as if they were proposals. Only the full literature covers them."""
    found = search_openalex(
        "chaos Hamiltonian numerical",
        limit=25,
        year_min=cutoff + 1,
        issns=[j.issn for j in DYNAMICS_JOURNALS],
        raise_on_failure=True,
    )
    rows = []
    for paper in [p for p in found if len(p.abstract) > 400][:count]:
        text = f"{paper.title}. {paper.abstract}"
        rows.append(
            {
                "paper": paper.to_dict(),
                "all_years": _overlap(check(models, config, paper.title, text)),
                "until_cutoff": _overlap(check(models, config, paper.title, text, until=cutoff)),
            }
        )
    return rows


def control_topics(
    fields: list[str], count: int, max_hours: float, ask: Callable[[str], str]
) -> list[Topic]:
    """Topics from the model alone."""
    payload = _ask_json(
        ask,
        CONTROL_PROMPT.format(fields=", ".join(fields), count=count, max_hours=max_hours),
    )
    # The finder's own rules for a usable topic ask for a gap; these topics have none.
    stand_in = [Gap("open_question", "", ())]
    topics = (_topic({**e, "gaps": [1]}, stand_in, max_hours) for e in _entries(payload, "topics"))
    return [replace(t, gaps=()) for t in topics if t][:count]


def _propose(
    models: Models, config: RCConfig, out: Path, args: argparse.Namespace
) -> list[tuple[str, dict[str, Any]]]:
    """Both sets of topics, each with its origin."""
    earlier = _load(out / "results.json", [])
    if earlier:
        return [(r["origin"], r["topic"]) for r in earlier]
    found = find_topics(
        args.fields,
        search=lambda field: search_papers(
            field,
            limit=40,
            year_min=args.cutoff - 2,
            year_max=args.cutoff,
            s2_api_key=config.llm.s2_api_key,
        ),
        read=models.asker("literature"),
        propose=models.asker("reasoning"),
        count=args.count,
        max_hours=args.max_hours,
        year_max=args.cutoff,
    )
    _save(out / "berb_topics.json", found.to_dict())
    control = control_topics(args.fields, args.count, args.max_hours, models.asker("reasoning"))
    print(f"{len(found.topics)} topics from Berb, {len(control)} from the model alone")
    return [("berb", t.to_dict()) for t in found.topics] + [
        ("control", t.to_dict()) for t in control
    ]


def main(argv: list[str] | None = None) -> int:
    """Run the back-test and write its files."""
    parser = argparse.ArgumentParser(description="Back-test the topic finder (paid calls)")
    parser.add_argument("--config", "-c", required=True)
    parser.add_argument("--output", "-o", required=True)
    parser.add_argument("--max-cost", type=float, required=True, help="Dollars, all runs together")
    parser.add_argument("--cutoff", type=int, default=2024)
    parser.add_argument("--count", type=int, default=8, help="Topics in each set")
    parser.add_argument("--calibration", type=int, default=4, help="Published papers to check")
    parser.add_argument("--max-hours", type=float, default=24)
    parser.add_argument("--fields", nargs="+", default=list(FIELDS))
    args = parser.parse_args(argv)

    config = RCConfig.load(Path(args.config), check_paths=False)
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    models = Models(config, out, args.max_cost)

    if not (out / "calibration.json").exists():
        rows = calibrate(models, config, args.cutoff, args.calibration)
        _save(out / "calibration.json", rows)
        print(f"Calibration done, ${models.spent:.2f} spent")

    if not (out / "topics.json").exists():
        _save(out / "topics.json", _propose(models, config, out, args))
    proposed = _load(out / "topics.json", [])

    rows = []
    for origin, topic in proposed:
        text = f"{topic['question']} {topic['prediction']}"
        before = check(models, config, topic["title"], text, until=args.cutoff)
        later = check(models, config, topic["title"], text, after=args.cutoff)
        rows.append(
            {
                "origin": origin,
                "topic": topic,
                "until_cutoff": _overlap(before),
                "after_cutoff": _overlap(later),
                "before": before.to_dict(),
                "later": later.to_dict(),
            }
        )
        _save(out / "results.json", rows)

    order = list(range(len(rows)))
    random.Random(args.cutoff).shuffle(order)
    _save(out / "key.json", [rows[i]["origin"] for i in order])
    blind = ["# Topics to rate from 1 to 5"]
    for number, index in enumerate(order, 1):
        t = rows[index]["topic"]
        blind += [
            f"\n## {number}. {t['title']}\n",
            t["question"],
            f"\n- Prediction: {t['prediction']}",
            f"- Method: {t['method']}",
        ]
    (out / "blind.md").write_text("\n".join(blind) + "\n", encoding="utf-8")

    for origin in ("berb", "control"):
        mine = [r for r in rows if r["origin"] == origin]
        done = sum(r["until_cutoff"] == Overlap.FULL for r in mine)
        unknown = sum(r["until_cutoff"] == Overlap.UNKNOWN for r in mine)
        later_count = sum(r["after_cutoff"] == Overlap.FULL for r in mine)
        print(
            f"{origin}: {len(mine)} topics, {done} already done by {args.cutoff} "
            f"({unknown} could not be checked), {later_count} published later"
        )
    print(f"Spent ${models.spent:.2f} of ${args.max_cost:.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
