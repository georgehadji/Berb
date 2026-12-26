---
type: process
status: verified
verified: 2026-12-26 at 017fba8
consumes: [checkpoint, contract]
produces: [checkpoint]
---

# Resume a run

`berb run --resume` finds an earlier run directory and continues it from the first stage that is not done.

## Input → Movement → Output

The input is a run directory with a `checkpoint.json`. The command picks the directory, restores its topic, and asks the checkpoint for the next stage. The output is a normal `execute_pipeline` call that starts at that stage in the same directory.

## Why this shape

The next stage is computed from the set of completed stages, not from the last one that finished. Stages run in parallel and a pivot takes stages back, so "one after the last" could skip work that was never done.

## Steps

1. `berb/cli.py`, `cmd_run`: without `--output`, it looks in `artifacts/` for `rc-*` directories that have a checkpoint and takes the newest. If `--topic` is given, only runs whose `topic.txt` matches are considered. If none is found it warns and starts a new run.
2. It restores the topic from `topic.txt`, overriding the one in config. Nothing else is restored: model, provider, gates and uploads come from the current config and flags.
3. `berb/pipeline/checkpoint.py`, `load_checkpoint` returns the state. A complete run prints a message and exits with code 0. An unreadable file gives a warning and starts from stage 1. Otherwise the run starts at `next_stage`.
4. `berb/pipeline/runner.py`, `execute_pipeline` builds its levels from that stage onward and runs them as usual. Stages that ended FAILED or BLOCKED_APPROVAL were never in the completed set, so they run again.

`--from-stage` is the other door and wins over the checkpoint. It calls `berb/pipeline/iterative.py`, `supersede_from_stage`, which moves the outputs of that stage and all later ones into `superseded/` and removes them from the checkpoint. For stage 15 or earlier the decision history moves too, so the pivot budget starts again. It works on the directory from `--output` or `--resume`; with neither, `cmd_run` creates a new directory that has no earlier outputs to read.

## If you change this

- **Hits:** what a pivot writes. `_version_rollback_stages` in `iterative.py` must remove the rolled-back stages from the checkpoint, or a resume jumps ahead to paper writing.
- **Hits:** stage outputs left in place. Readers prefer the highest stage number (`berb/pipeline/_io_helpers.py`, `_find_prior_file`), so an old later stage would feed a re-run earlier one.
- **Hits:** tests `tests/test_resume_pivot.py`, `tests/test_berb_cli.py`, `tests/test_berb_checkpoint.py`.
- **Does not hit:** `event_log.json`; a resume does not read it.

Checked against the working tree, which had uncommitted edits to `berb/cli.py`, `berb/pipeline/iterative.py`, `berb/pipeline/_io_helpers.py` and `tests/test_resume_pivot.py`.

## Surfaces

| Surface | Role |
|---|---|
| `berb run --resume`, `berb run --from-stage` | the two ways in |

## See

- Objects: [checkpoint](../objects/pipeline-core/checkpoint.md), [runner](../objects/pipeline-core/runner.md), [contract](../objects/pipeline-core/contract.md)
- Source: `berb/cli.py`, `berb/pipeline/checkpoint.py`, `berb/pipeline/iterative.py`
