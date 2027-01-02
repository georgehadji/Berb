---
type: object
cluster: pipeline-core
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/pipeline/stage_impls/
---

# Stage implementations and the registry

The 23 stage functions, one `@register_stage` each, spread over 12 modules in `berb/pipeline/stage_impls/`, plus the registry that maps a stage to its function (`berb/pipeline/registry.py`, `get_registration`).

## Why this shape

Registration is by import side effect. `berb/pipeline/executor.py` imports every `_execute_*` name, which runs the decorators. `get_registration(stage).fn` is then all that `execute_stage` reads from the registry. A stage module that is not imported there has no implementation.

## Shape

- Modules and their stages: `_topic` (1-2), `_literature` (3-6), `_synthesis` (7-8), `_experiment_design` (9), `_code_generation` (10), `_execution` (11-13), `_analysis` (14-15), `_paper_writing` (16-17), `_review` (18-20), `_archive` (21), `_export` (22), `_citations` (23).
- `berb/pipeline/stage_impls/_refinement.py`, `run_refinement_loop` registers no stage. It is the glue for the score-gated revision loop and only `berb/pipeline/stage_impls/_review.py` imports it.
- An implementation takes `(stage_dir, run_dir, config, adapters, *, llm=None)`, optionally also `prompts`, and returns a `StageResult`. Example: `berb/pipeline/stage_impls/_topic.py`, `_execute_topic_init`.
- Helpers shared between stages live in `berb/pipeline/_helpers.py` and its sibling `_*_helpers` modules, not in `stage_impls/`.
- With `experiment.design_checks` on, stage 9 adds a `checks:` list to the plan of a numerical study (`berb/reasoning/pre_mortem.py`); the program prints `check: <name> = <value>`; stage 14 decides each one (`berb/experiment/checks.py`) and writes `checks` to `experiment_summary.json`. `statements_block` shows them to stages 14, 15, 16, 17 and 18.
- With `research.challenge_decision` on, stage 15 has a decision that conflicts with the verdicts or checks of the run argued by two vendors and decided by a third (`berb/reasoning/debate.py`, `decision_challenge.json`). Without a valid answer the decision stands.
- With `writing.refinement.strategy: objections` stage 18 writes `objections.json` (`_objections.py`). With `enabled: true` too, stage 19 answers the confirmed comments passage by passage and has the critics read the whole text again (`_corrections.py`, rules in `berb/review/consensus.py` and `corrections.py`). It writes `review_log.jsonl`, `open_points.md` and `open_points.json`; stage 20 puts the last into `quality_report.json`. Paid replies are kept in `correction_replies.jsonl`, so a restarted stage does not pay twice. With `max_experiments: 1` or `2` a comment that needs a number that was not measured gets a small Julia run (`berb/experiment/supplement.py`): rule saved first, reviewed program, known result, verdict by code. Results are in `supplement_results.json`, programs in `extra_run_<id>/`. Without comments of stage 18 the stage works as before.
- The registry carries `depends_on` and `contract` but nothing reads them at run time; see [[contract]].

## Connected to

- **owns:** per-stage behaviour and the use of prompts.
- **joins:** [[executor]] (imports and calls), [[contract]] (must produce the declared `output_files`), `prompts.default.yaml` through `berb/prompts.py`, `PromptManager`.
- **looks-like-but-is-not:** `berb/pipeline/code_agent.py`, `berb/pipeline/experiment_repair.py` and `berb/pipeline/opencode_bridge.py`: helpers that live beside the runner rather than in `stage_impls/`, and register no stage.

## If you change this

- **Hits:** the stage's declared `output_files` and the `input_files` of later stages ([[contract]]); `tests/test_berb_executor.py` and stage-specific tests; the names `executor.py` re-exports for other modules.
- **Does not hit:** order, gates and rollback; those sit in [[stage]], [[contract]] and [[runner]].
- **Watch:** adding a stage means a new `Stage` member, a `CONTRACTS` entry, an import in `executor.py`, and the decorator. A missing import fails only at run time.

Checked against the working tree, which had uncommitted edits to `berb/prompts.py`, `tests/test_berb_executor.py` and three modules here: `berb/pipeline/stage_impls/_code_generation.py`, `berb/pipeline/stage_impls/_execution.py`, `berb/pipeline/stage_impls/_experiment_design.py`.

## See

- Source: `berb/pipeline/stage_impls/`, `berb/pipeline/registry.py`
