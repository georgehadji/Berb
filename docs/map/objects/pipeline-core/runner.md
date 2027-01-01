---
type: object
cluster: pipeline-core
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/pipeline/runner.py
---

# execute_pipeline (runner)

The async orchestrator (`berb/pipeline/runner.py`, `execute_pipeline`). It walks stages in DAG levels, handles gates, pivots and failure policy, then writes the summary, cost report, lessons and packaged deliverables.

## Why this shape

Order comes from `resolve_stage_order(from_stage)` and then `_build_dag_levels`. Stages in one level run together through `asyncio.gather`; each stage body runs in a thread through `asyncio.to_thread`. A pivot is recursion: a `pivot` or `refine` decision at stage 15 re-enters `execute_pipeline` from a rollback target with `_pivot_depth + 1`, capped by `MAX_DECISION_PIVOTS`.

With today's contracts three levels hold two stages: CODE_GENERATION with RESOURCE_PLANNING, QUALITY_GATE with EXPORT_PUBLISH, and KNOWLEDGE_ARCHIVE with CITATION_VERIFY. The quality gate therefore runs beside the export, not before it.

## Shape (movement, in order)

1. Open `EventStore` (`event_log.json`), start tracing at depth 0, reset the cost tracker only if asked, and write `topic.txt` once.
2. Before each level, check `stop_event`; if it is set, the run ends with final status `stopped`.
3. When stage 7 is due, `_maybe_run_discovery`: if `research.discovery.enabled`, the depth is 0, `to_stage` is None and gates are approved automatically, run the discovery loop. If it promoted a result, checkpoint stages 7 to 15 and skip them. A stop during the loop ends the run before stage 7, so a resume runs the loop again.
4. Per stage: `_execute_single_stage`, then `_run_sync_stage_internal`, then [[executor]]. A heartbeat is written before and after the stage; a [[checkpoint]] is written only on DONE.
5. All results of a level are recorded before any of them is acted on, so a failing stage does not drop a finished sibling.
6. Stage 14 DONE with `experiment.repair.enabled` runs `_run_diagnosis_and_repair`. Stage 15 DONE with a pivot or refine decision calls `_handle_pivot`, which archives the rolled-back stages and recurses within the same `to_stage`.
7. FAILED stops the run unless `skip_noncritical` is set and the stage is in `NONCRITICAL_STAGES`. BLOCKED_APPROVAL stops it only with `stop_on_gate`. `gate_policy` turns the project mode and the auto-approve flag into those two settings.
8. Epilogue: `pipeline_summary.json`, `cost_report.json` (outermost call only), evolution lessons, the MetaClaw post hook, `package_deliverables`. Errors in lessons, MetaClaw and packaging are logged and swallowed.

## Connected to

- **owns:** event log writing, pivot recursion, level scheduling, the stop check.
- **joins:** [[stage]], [[contract]] (`depends_on`), [[executor]], [[checkpoint]], `berb/pipeline/discovery.py`, `run_discovery`, and `berb/pipeline/iterative.py`, `_version_rollback_stages` (rollback helpers only; the module runs no loop).

## If you change this

- **Hits:** every caller of `execute_pipeline`: `berb/cli.py`, `cmd_run` (`berb run`, including `--resume`); `berb/cli.py`, `cmd_literature` (stages 1 to 8); `berb/server/routes/pipeline.py`, `start_pipeline`; `berb/pipeline/discovery.py`, `make_stage_slice_executor`; and three recursive calls in `_handle_pivot`. Changing the signature or the return value hits all of them.
- **Hits:** tests `tests/test_berb_runner.py`, `tests/test_discovery_pipeline.py`, `tests/test_honest_status.py`, `tests/e2e_real_llm.py`.
- **Does not hit:** what a stage does or how outputs are validated; that is [[executor]] and [[contract]].
- **Watch:** a pass-through parameter must be added to the three recursive calls as well, or it is lost after the first pivot.

Checked against the working tree, which had uncommitted edits to `berb/cli.py` and `berb/pipeline/iterative.py`.

## Surfaces

| Surface | Role |
|---|---|
| `berb run`, `--resume` | calls it |
| `berb literature` | calls it with `to_stage` set to HYPOTHESIS_GEN |
| `berb serve` pipeline route | calls it with `skip_noncritical` and a stop event |
| discovery loop | calls it once per slice, stages 7 to 15 |

## See

- Source: `berb/pipeline/runner.py`
- Process: [run one stage](../../processes/run-one-stage.md), [resume a run](../../processes/resume-a-run.md)
