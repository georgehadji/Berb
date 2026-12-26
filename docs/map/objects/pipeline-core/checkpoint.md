---
type: object
cluster: pipeline-core
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/pipeline/checkpoint.py
---

# Checkpoint and heartbeat

The set of completed stages (`checkpoint.json`) and a liveness file (`heartbeat.json`) in the run directory. Main functions: `berb/pipeline/checkpoint.py`, `write_checkpoint`, plus `load_checkpoint`, `forget_completed` and `write_heartbeat` in the same file.

## Why this shape

Resume must never read a half-written file, so a write goes through a temp file, an fsync and an atomic replace. `CheckpointManager` adds a lock because stages in one DAG level finish at the same time. The file stores a set, not one "last stage", because with parallel levels, rollbacks and `--from-stage` the last stage to finish does not tell you what is still missing.

## Shape

- `checkpoint.json` holds `last_completed_stage`, `last_completed_name`, `completed_stages`, `run_id`, `timestamp` and `checksum`.
- `load_checkpoint` returns None when there is no file, otherwise a `CheckpointState` with `completed`, `next_stage`, `complete` and `unreadable`. `next_stage` is the first stage in DAG order that is not completed, ignoring stages before the earliest completed one. If stages 1 to 6 and 16 are done, it is stage 7.
- A file without `completed_stages` (an older run) is read as "everything up to the last completed stage".
- `write_checkpoint` runs only when a stage is DONE. A stage that ends BLOCKED_APPROVAL or FAILED is not in the set, so a resumed run repeats it.
- `forget_completed` removes stages from the set when a pivot or `--from-stage` makes them invalid, and deletes the file when nothing remains.
- The checksum covers only stage, name and run id (`_checksum`). It does not cover `completed_stages`. A missing checksum is accepted as an older format.
- `read_checkpoint` is a thin wrapper over `load_checkpoint`. `resume_from_checkpoint` has no caller outside tests.
- The heartbeat holds the process id, the last stage and a timestamp, and is written at the start and the end of every stage whatever its status.

## Connected to

- **owns:** the `checkpoint.json` and `heartbeat.json` formats.
- **joins:** [[runner]] (writes), `berb/cli.py`, `cmd_run` (reads for `--resume`), `berb/pipeline/iterative.py`, `supersede_from_stage` (forgets stages), [[contract]] (DAG order for `next_stage`).
- **looks-like-but-is-not:** `event_log.json`, the `EventStore` in [[stage]]. It records transitions; resume does not read it.

## If you change this

- **Hits:** four places parse `checkpoint.json` themselves instead of calling `load_checkpoint`: `berb/mcp/server.py`, `_handle_get_status`; `berb/server/routes/pipeline.py`, `list_runs` and `get_run`; `berb/server/routes/projects.py`; `berb/pipeline/run_status.py`, `read_run_status`.
- **Hits:** `heartbeat.json` readers: `sentinel.sh`, `scripts/sentinel.sh` and `read_run_status`.
- **Hits:** adding a field to the checkpoint: the checksum does not cover it.
- **Hits:** tests `tests/test_berb_checkpoint.py`, `tests/test_checkpoint.py`, `tests/test_checkpoint_regression.py`, `tests/test_resume_pivot.py`, `tests/test_honest_status.py`, `tests/test_berb_cli.py`, `tests/test_berb_sentinel.py`.
- **Does not hit:** `execute_stage` and stage outputs.

Checked against the working tree, which had uncommitted edits to `berb/cli.py`, `berb/pipeline/iterative.py` and `tests/test_resume_pivot.py`.

## Surfaces

| Surface | Role |
|---|---|
| `berb run --resume` | reads |
| runner | writes |
| server, MCP, dashboard | read the status |
| `sentinel.sh` | reads `heartbeat.json` |

## See

- Source: `berb/pipeline/checkpoint.py`
- Process: [resume a run](../../processes/resume-a-run.md)
