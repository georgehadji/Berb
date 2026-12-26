---
type: object
cluster: pipeline-core
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/pipeline/executor.py
---

# execute_stage (executor)

Runs ONE stage and returns a `StageResult` (`berb/pipeline/executor.py`, `execute_stage`). It is synchronous; the runner wraps it in a thread.

## Why this shape

The executor is the seam between orchestration and stage code. It owns the checks that make a stage honest: input present, output present and non-empty, gate blocking. Stage implementations only produce files. It also builds the LLM client and passes it in, so implementations get `llm=None` when nothing is configured.

## Shape (movement)

1. Create `stage-NN/` under the run directory and load `CONTRACTS[stage]`.
2. A missing entry of `input_files` gives FAILED with decision `retry` before the stage runs. This path returns before `stage_health.json` is written.
3. Build the client with `create_llm_client`. A client that is not ACP and lacks `base_url` or `api_key` becomes `llm=None`.
4. Look up the implementation in the registry. Pass `prompts=` only if its signature accepts it. Any exception becomes FAILED with decision `retry`.
5. If the stage is DONE, check that every `output_files` entry exists and is non-empty (for a directory: holds something); otherwise FAILED with decision `retry`.
6. Optional MetaClaw PRM gate, by default at stages 5, 9, 15 and 20. A score of -1.0 turns DONE into FAILED. An unavailable scorer leaves the stage DONE, and errors here do not block.
7. A gate stage that is DONE and not auto-approved becomes BLOCKED_APPROVAL with decision `block`. With `auto_approve_gates` it stays DONE and nothing is recorded about the approval.
8. Notify on failure, write the stage metadata and `stage_health.json`, return.

The decision value `retry` is a label. Nothing in the runner re-runs the stage because of it.

## Connected to

- **owns:** output validation, gate blocking, the LLM client guard, the per-stage health file.
- **joins:** [[contract]] (inputs and outputs), [[stage]] (gate table), [[stage-impls]] (registry lookup), [[llm-factory]] (client), and `berb/pipeline/runner.py`, `_run_sync_stage_internal`, its only production caller.
- **looks-like-but-is-not:** the import block at the top is not unused code. Importing the `stage_impls` modules is what fires the `@register_stage` decorators; removing an import unregisters that stage, and it fails with "No stage implementation registered".

## If you change this

- **Hits:** every stage result and every run. Tests that call it: `tests/test_berb_executor.py`, `tests/test_e2e_pipeline.py`, `tests/test_e2e_full_pipeline.py`. `tests/test_honest_status.py` replaces it with a stand-in.
- **Hits:** names re-exported for old callers. Modules that import them from here include `berb/pipeline/packaging.py`, `_extract_paper_title`; `berb/pipeline/code_agent.py`, `_extract_multi_file_blocks`; and `berb/pipeline/metaclaw_post.py`, `StageResult`. Check importers before removing a re-export.
- **Does not hit:** stage order, pivots and checkpoints; those are [[runner]] and [[checkpoint]].

Checked against the working tree, which had uncommitted edits to `tests/test_berb_executor.py`.

## See

- Source: `berb/pipeline/executor.py`
- Process: [run one stage](../../processes/run-one-stage.md)
