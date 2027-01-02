"""Run only the review by several models on a finished run, and report. PAID: real model calls.

Nothing in the run folder changes; the report goes to --out.

    python scripts/review_run.py RUN_DIR --config run.yaml --out DIR --max-cost 2.50 [--paper FILE]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv

from berb.config import RCConfig
from berb.llm.client import LLMClient
from berb.llm.cost_tracker import get_cost_tracker
from berb.llm.registry import routes_by_stage
from berb.pipeline.stage_impls._objections import collect_evidence, review, write_report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--max-cost", type=float, required=True, help="hard limit in USD")
    parser.add_argument("--paper", type=Path, help="default: stage-19/paper_revised.md")
    args = parser.parse_args()
    if args.max_cost <= 0:
        parser.error("--max-cost must be above 0")
    if (args.out / "objections.json").exists():
        parser.error(f"{args.out} already holds a review; choose another folder")
    load_dotenv()
    config = RCConfig.load(args.config, check_paths=False)
    if not routes_by_stage(config):
        parser.error("the config needs llm.provider: openrouter and models.by_stage: true")

    source = args.paper or args.run_dir / "stage-19" / "paper_revised.md"
    paper = source.read_text(encoding="utf-8")
    tracker = get_cost_tracker()
    tracker.set_limit(args.max_cost)
    found = review(
        collect_evidence(args.run_dir, paper),
        config,
        LLMClient.from_rc_config(config),
        keep_usd=0.0,
    )
    args.out.mkdir(parents=True, exist_ok=True)
    write_report(args.out, found, paper)
    counts = {
        str(s): sum(o.status is s for o in found.objections)
        for s in {o.status for o in found.objections}
    }
    print(f"{counts}, ${tracker.total_usd():.2f}, report in {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
