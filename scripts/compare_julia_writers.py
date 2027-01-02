"""Compare the two writers of Julia experiments: Berb itself and AI Orchestrator.

Each writer gets the same three problems, whose answers are known here and not told to it. Stage 10
runs as in the pipeline (checks, known-result run, repairs, review); then the program runs and its
numbers are compared with the answers. PAID: real model calls, at most $0.44 per program and $2.64
in total. A finished program is not repeated: run the same command again to go on.

    python scripts/compare_julia_writers.py --config config.berb.yaml --orchestrator DIR --out DIR
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
import urllib.error
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from berb.config import ExperimentConfig, OrchestratorConfig, RCConfig, SandboxConfig
from berb.domains.detector import get_profile
from berb.experiment import julia
from berb.experiment.sandbox import ExperimentSandbox
from berb.llm.client import _REASONING_HEADROOM, LLMClient, LLMResponse
from berb.llm.cost_tracker import get_cost_tracker, stage_attribution
from berb.llm.openrouter_models_data import OPENROUTER_MODELS
from berb.pipeline.stage_impls._julia_generation import generate_julia_project
from berb.pipeline.stages import StageStatus

PER_PROGRAM_USD = 0.44
TOTAL_USD = 2.64
# What the Orchestrator may use of that; the rest pays for Berb's repairs and review of its draft.
ORCHESTRATOR_USD = 0.27
# Tokens, reasoning included. A call with room for fewer would be paid for and cut off.
SMALLEST_ANSWER = 8000
RUN_SECONDS = 120
WRITERS = ("berb", "orchestrator")


@dataclass(frozen=True)
class Problem:
    topic: str
    plan: str
    answers: dict[str, tuple[float, float]]  # condition: (answer, relative tolerance)


PROBLEMS = {
    "standard_map": Problem(
        "Maximal Lyapunov exponent of the standard map",
        """Standard map: p' = p + K sin(x), x' = x + p' (both mod 2 pi).
Primary metric: the maximal Lyapunov exponent per iteration, from the tangent map, for one orbit per
seed. Each orbit starts at a random point within 0.01 of the unstable fixed point x = p = 0.
conditions: [K3, K7, K10], with K = 3, 7 and 10. Use 3 seeds and at least 1,000,000 iterations.""",
        # Reference: a separate Julia program, 2e6 to 2e7 iterations, 3 orbits each.
        # The start is in the chaotic sea: in a regular island, which K = 3 has, the exponent is 0.
        {"K3": (0.6659, 0.03), "K7": (1.2760, 0.01), "K10": (1.6197, 0.01)},
    ),
    "henon_heiles": Problem(
        "Maximal Lyapunov exponent in the Henon-Heiles system",
        """H = (px^2 + py^2 + x^2 + y^2)/2 + x^2 y - y^3/3, unit time.
Primary metric: the maximal Lyapunov exponent per unit time, from the variational equations.
conditions: [E8, E6], with energy E = 1/8 and E = 1/6. Each starts at x = 0, y = -0.25, py = 0 and
px > 0 from the energy. Integrate for a time of at least 200,000. The 3 seeds choose only the initial
deviation vector. The relative energy error must stay below 1e-5.""",
        # Reference: 4th-order Yoshida, step 0.05: 0.0433 and 0.0446 for times 1e5 and 1e6; 0.1246.
        {"E8": (0.0446, 0.10), "E6": (0.1246, 0.07)},
    ),
    "lagrange_point": Problem(
        "Linear dynamics near the Lagrange point L4 of the circular restricted three-body problem",
        """Planar circular restricted three-body problem in rotating units (mean motion 1, distance of
the primaries 1, mass ratio mu). Work at the equilibrium point L4.
Primary metric, different for each condition:
conditions: [growth, short_period, long_period]
- growth: the largest growth rate (real part of the exponents) of a deviation at L4, mu = 0.05.
- short_period and long_period: the two periods of small oscillations about L4 for the Earth-Moon
  value mu = 0.0121505856, in rotating units.
Integrate the variational equations at L4 numerically and get all three from that solution. Seeds
choose the initial deviations.""",
        {},  # filled in below from the characteristic equation
    ),
}


def _l4_answers() -> dict[str, tuple[float, float]]:
    """The roots of s^4 + s^2 + (27/4) mu (1 - mu) = 0."""

    def squares(mu: float) -> tuple[complex, complex]:
        root = complex(1 - 27 * mu * (1 - mu)) ** 0.5
        return (-1 + root) / 2, (-1 - root) / 2

    growth = max(abs((square**0.5).real) for square in squares(0.05))
    slow, fast = (abs(square) ** 0.5 for square in squares(0.0121505856))
    return {
        "growth": (growth, 0.02),
        "short_period": (2 * math.pi / fast, 0.01),
        "long_period": (2 * math.pi / slow, 0.01),
    }


PROBLEMS["lagrange_point"].answers.update(_l4_answers())


class Stopped(BaseException):
    """Not an Exception: nothing in the pipeline may catch it and go on spending."""


class Counted:
    """The model client with a hard limit: no call starts that could cost more than what is left."""

    def __init__(self, client: LLMClient, *, may_write: bool) -> None:
        self._client = client
        self._may_write = may_write
        self._send = client._raw_call
        client._raw_call = self._limited  # type: ignore[method-assign]
        self.calls: dict[str, int] = {"write": 0, "repair": 0, "review": 0, "refused": 0}
        self.first_problem = ""
        self.lost_usd = 0.0  # calls that may have been billed although no answer came

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def spent(self) -> float:
        """What this program has cost so far, in dollars."""
        return float(get_cost_tracker().total_usd()) + self.lost_usd

    def _limited(
        self,
        model: str,
        messages: list[dict[str, Any]],
        max_tokens: int,
        *args: Any,
        **options: Any,
    ) -> LLMResponse:
        price = OPENROUTER_MODELS[model]
        # Three characters a token is more than Julia and English need.
        question = sum(len(str(m["content"])) for m in messages) / 3 * price.input_price / 1e6
        room = int((PER_PROGRAM_USD - self.spent() - question) / price.output_price * 1e6)
        if room < SMALLEST_ANSWER:
            raise Stopped(f"spending limit: ${self.spent():.3f} used")
        # The client adds the headroom for reasoning to max_tokens.
        headroom = _REASONING_HEADROOM.get(options.get("effort", ""), 0)
        answer = min(max_tokens + headroom, room)
        try:
            return self._send(model, messages, answer - headroom, *args, **options)
        except urllib.error.HTTPError:
            raise  # refused by the provider, so not billed
        except Exception:
            self.lost_usd += question + answer * price.output_price / 1e6
            raise

    def chat(self, messages: list[dict[str, Any]], **options: Any) -> LLMResponse:
        prompt = str(messages[-1]["content"])
        kind = {"Review this": "review", "Fix these p": "repair"}.get(prompt[:11], "write")
        if kind == "write" and not self._may_write:
            raise Stopped("the Orchestrator gave no usable project")
        if kind == "repair" and not self.first_problem:
            self.first_problem = prompt[:1500]
        try:
            response = self._client.chat(messages, **options)
        except Stopped:
            self.calls["refused"] += 1
            if kind == "write":
                raise
            # No answer changes nothing: the project is judged as it is.
            return LLMResponse(content="", model="")
        self.calls[kind] += 1
        return response


def judge(answers: dict[str, tuple[float, float]], metrics: dict[str, Any]) -> dict[str, Any]:
    """Compare the mean over the seeds of each condition with its answer."""
    found: dict[str, Any] = {}
    for condition, (answer, tolerance) in answers.items():
        values = [
            float(value)
            for name, value in metrics.items()
            if name.startswith(f"{condition}/") and name.endswith("/value") and name.count("/") == 2
        ]
        mean = statistics.fmean(values) if values else math.nan
        found[condition] = {
            "answer": answer,
            "mean": mean,
            "seeds": len(values),
            "right": abs(mean - answer) <= tolerance * abs(answer),
        }
    return found


def run_one(config: RCConfig, name: str, writer: str, folder: Path) -> dict[str, Any]:
    """Write, run and judge one program."""
    problem = PROBLEMS[name]
    profile = get_profile("physics_chaos")
    assert profile is not None
    experiment = replace(
        config.experiment,
        orchestrator=replace(config.experiment.orchestrator, enabled=writer == "orchestrator"),
    )
    config = replace(
        config, experiment=experiment, research=replace(config.research, topic=problem.topic)
    )
    stage = folder / "stage-10"
    stage.mkdir(parents=True, exist_ok=True)
    get_cost_tracker().reset()
    client = LLMClient.from_rc_config(config)
    client.config.timeout_sec = 900  # a long answer with reasoning
    llm = Counted(client, may_write=writer == "berb")
    started = time.monotonic()
    error = ""
    try:
        with stage_attribution(10):
            result = generate_julia_project(
                stage, folder, config, profile, problem.plan, cast(LLMClient, llm)
            )
        if result.status is not StageStatus.DONE:
            error = result.error or "stage 10 failed"
    except Stopped as stop:
        error = str(stop)
    outcome: dict[str, Any] = {
        "problem": name,
        "writer": writer,
        "cost_usd": round(llm.spent(), 4),
        "write_seconds": round(time.monotonic() - started),
        "berb_calls": llm.calls,
        "first_problem": llm.first_problem,
        "error": error[:1500],
    }
    project = stage / "experiment"
    if not error:
        run = ExperimentSandbox(experiment.sandbox, folder / "run").run_project(
            project, timeout_sec=RUN_SECONDS
        )
        outcome["run"] = {
            "returncode": run.returncode,
            "seconds": round(run.elapsed_sec, 1),
            "timed_out": run.timed_out,
            "stderr": run.stderr[-1000:],
        }
        outcome["results"] = judge(problem.answers, run.metrics)
        outcome["lines"] = sum(
            len(code.splitlines()) for code in julia.read_sources(project).values()
        )
    outcome["right"] = bool(outcome.get("results")) and all(
        result["right"] for result in outcome["results"].values()
    )
    return outcome


def main() -> int:
    """Run what is not done yet, within the limits, and print the table."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--config", required=True)
    parser.add_argument("--orchestrator", required=True, help="folder of AI Orchestrator")
    parser.add_argument("--python", default="", help="Python of AI Orchestrator")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--only", choices=tuple(PROBLEMS), help="one problem")
    args = parser.parse_args()
    config = RCConfig.load(args.config, check_paths=False)
    config = replace(
        config,
        experiment=ExperimentConfig(
            mode="sandbox",
            metric_key="value",
            time_budget_sec=RUN_SECONDS,
            sandbox=SandboxConfig(julia_validation_timeout_sec=60),
            orchestrator=OrchestratorConfig(
                path=args.orchestrator,
                python=args.python,
                api_key_env=config.llm.api_key_env,
                budget_usd=ORCHESTRATOR_USD,
                timeout_sec=1200,
            ),
        ),
    )
    missing = julia.unavailable(config.experiment)
    if missing:
        print(missing, file=sys.stderr)
        return 1
    args.out.mkdir(parents=True, exist_ok=True)
    outcomes = {
        path.stem: json.loads(path.read_text(encoding="utf-8")) for path in args.out.glob("*.json")
    }
    for name in [args.only] if args.only else PROBLEMS:
        for writer in WRITERS:
            key = f"{name}-{writer}"
            if key in outcomes:
                continue
            spent = sum(outcome["cost_usd"] for outcome in outcomes.values())
            if spent + PER_PROGRAM_USD > TOTAL_USD + 1e-9:
                print(f"Stopped at ${spent:.2f}: the next program could pass ${TOTAL_USD:.2f}")
                return 1
            # Kept as a charge of the whole limit if the computer stops half way.
            path = args.out / f"{key}.json"
            started = {"problem": name, "writer": writer, "right": False, "error": "interrupted"}
            path.write_text(json.dumps({**started, "cost_usd": PER_PROGRAM_USD}), encoding="utf-8")
            outcomes[key] = run_one(config, name, writer, args.out.resolve() / key)
            path.write_text(json.dumps(outcomes[key], indent=2), encoding="utf-8")
            print(_line(outcomes[key]), flush=True)
    print("\nAll programs:")
    for outcome in outcomes.values():
        print(_line(outcome))
    print(f"Total: ${sum(outcome['cost_usd'] for outcome in outcomes.values()):.3f}")
    return 0


def _line(outcome: dict[str, Any]) -> str:
    means = {name: round(r["mean"], 5) for name, r in outcome.get("results", {}).items()}
    return (
        f"{outcome['problem']:15} {outcome['writer']:13} {'RIGHT' if outcome['right'] else 'wrong'} "
        f"${outcome['cost_usd']:.3f} {outcome.get('write_seconds', '?')}s "
        f"{outcome.get('berb_calls', '')} {means} {outcome['error'][:200]}"
    )


if __name__ == "__main__":
    # The key may be in the .env file, as for `berb`.
    try:
        from dotenv import load_dotenv

        load_dotenv(override=True)
    except ImportError:
        pass
    sys.exit(main())
