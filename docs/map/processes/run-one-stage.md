---
type: process
status: verified
verified: 2026-12-26 at 017fba8
consumes: [contract, stage, stage-impls, llm-factory]
produces: [checkpoint]
---

# Run one stage

One stage goes from its declared inputs to a checkpoint, or to a recorded failure.

## Input → Movement → Output

The input is a stage, a run directory and the config. The runner starts the stage in a thread; the executor checks its inputs, runs the implementation, and checks its outputs. The output is a `StageResult`, and on success the stage is added to `checkpoint.json`.

## Why this shape

An implementation that says "done" is not believed. If the runner wrote the checkpoint on that word alone, a stage with an empty output file would be skipped on resume and the paper would be written from nothing.

## Steps

1. `berb/pipeline/runner.py`, `_execute_single_stage` appends a RUNNING event to the event log. Before PAPER_OUTLINE it first copies the best stage 14 result into place (`_promote_best_stage14`). It opens the cost attribution for this stage.
2. `berb/pipeline/runner.py`, `_run_sync_stage_internal` writes the heartbeat and calls `execute_stage` in a thread.
3. `berb/pipeline/executor.py`, `execute_stage` looks up each declared input with `berb/pipeline/_io_helpers.py`, `_read_prior_artifact`. A missing input ends the stage as FAILED before any LLM call.
4. It builds the LLM client, finds the implementation (`berb/pipeline/registry.py`, `get_registration`) and calls it. An exception becomes FAILED.
5. If the result is DONE, every declared output must exist and be non-empty, or the result becomes FAILED.
6. If it is still DONE, the optional MetaClaw quality score may turn it into FAILED.
7. If it is still DONE and the stage is a gate without auto-approval, it becomes BLOCKED_APPROVAL.
8. Back in `_run_sync_stage_internal`, the checkpoint is written only if the result is DONE. The heartbeat is written in every case.
9. `_execute_single_stage` appends the final event. `execute_pipeline` then decides whether the run goes on.

## If you change this

- **Hits:** the order of steps 5 to 8. A check placed after the checkpoint would let a rejected stage count as completed on resume.
- **Hits:** tests `tests/test_berb_executor.py`, `tests/test_berb_runner.py`, `tests/test_honest_status.py`.
- **Does not hit:** which stage runs next; that is [contract](../objects/pipeline-core/contract.md).

Checked against the working tree, which had uncommitted edits to `berb/pipeline/_io_helpers.py` and `tests/test_berb_executor.py`.

## Surfaces

| Surface | Role |
|---|---|
| `berb run`, `berb literature`, `berb serve`, discovery loop | start it, always through `execute_pipeline` |
| server, MCP, dashboard | read the events, heartbeat and checkpoint it leaves |

## See

- Objects: [runner](../objects/pipeline-core/runner.md), [executor](../objects/pipeline-core/executor.md), [contract](../objects/pipeline-core/contract.md), [checkpoint](../objects/pipeline-core/checkpoint.md), [stage-impls](../objects/pipeline-core/stage-impls.md)
- Source: `berb/pipeline/runner.py`, `berb/pipeline/executor.py`
