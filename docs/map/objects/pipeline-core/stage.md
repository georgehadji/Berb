---
type: object
cluster: pipeline-core
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/pipeline/stages.py
---

# Stage (enum, status, gate tables)

The 23 pipeline stages as an `IntEnum` (`berb/pipeline/stages.py`, `Stage`), plus status values and the gate, rollback and noncritical tables. Product word "stage"; code name `Stage`.

## Why this shape

The enum number is identity only. It is also the display number (`stage-NN/` directories) and the tie-break for DAG order. Execution order is NOT the enum order: it comes from `StageContract.depends_on` (see [[contract]]). The old `STAGE_SEQUENCE` and `NEXT_STAGE` tables were removed. Two functions that do `Stage(int(stage) + 1)` or minus 1 still assume number order: `advance` and `default_rollback_stage`.

## Shape

- `Stage` runs from 1 to 23. `StageStatus` and `TransitionEvent` describe one stage; `RunStatus` describes a whole run.
- `GATE_STAGES` holds 5, 9 and 20. `gate_required` also honours `security.hitl_required_stages`, which can only narrow that set, not add a stage to it.
- `DECISION_ROLLBACK` maps pivot to HYPOTHESIS_GEN (8) and refine to ITERATIVE_REFINE (13). `MAX_DECISION_PIVOTS` is 2.
- `NONCRITICAL_STAGES` holds 20 and 21. CITATION_VERIFY (23) is deliberately critical.
- `PHASE_MAP` and `phase_of` give the phase labels A to H, used for cost attribution by [[runner]].
- `StageTransitionEvent`, `PipelineState` and `EventStore` record events. `EventStore` writes `event_log.json` per run.

## Connected to

- **owned-by:** nothing; imported by everything below.
- **joins:** [[contract]] (order and I/O), [[runner]] (events, pivot, gates), [[executor]] (gate block), `berb/pipeline/run_status.py`, `read_run_status` (turns the event log, the summary and the heartbeat into one `RunStatus` for the dashboard, the server and MCP).
- **looks-like-but-is-not:** the `advance` state machine. Only `berb/pipeline/executor.py`, `execute_stage` calls it, and it discards the result. `GATE_ROLLBACK`, `TRANSITION_MAP` and `default_rollback_stage` are reached only through `advance` or by tests. The runner decides status, rollback and pivots itself. Real rollback uses `DECISION_ROLLBACK`, not `GATE_ROLLBACK`.
- **looks-like-but-is-not:** `berb/llm/output_limits.py`, `Stage`, a second enum with the same name. See [[llm-client]].

## If you change this

- **Hits:** adding or renumbering a stage. The code that must move with it: the `CONTRACTS` entry, a `@register_stage` implementation and its import in the executor, `PHASE_MAP` (a missing entry raises `KeyError` in `phase_of`), and the literal `< 23` in `advance`.
- **Hits:** places that hardcode 23 or a stage number elsewhere: `berb/config.py`, `hitl_required_stages` (range check); `berb/dashboard/collector.py`, `total_stages`; `berb/hooks/__init__.py`, `total_stages`; `berb/llm/output_limits.py`, `OUTPUT_TOKEN_LIMITS`; `berb/pipeline/discovery.py`, `DISCOVERY_FIRST_STAGE`. Stage-name tables also exist in `berb/evolution.py`, `berb/pipeline/metaclaw_post.py`, `berb/metaclaw_bridge/stage_skill_map.py` and `berb/skills/schema.py`.
- **Hits:** editing `GATE_STAGES` or `NONCRITICAL_STAGES` changes live behaviour: the gate block in the executor and the skip rule in the runner.
- **Hits:** tests `tests/test_berb_stages.py`, `tests/test_berb_contracts.py`, `tests/test_berb_executor.py`, `tests/test_critical_components.py`.
- **Does not hit:** editing `GATE_ROLLBACK` or `TRANSITION_MAP` changes no run behaviour; only `advance` and its tests read them.

The web user interface was not searched for stage numbers. Checked against the working tree, which had uncommitted edits to `tests/test_berb_executor.py`.

## Surfaces

| Surface | Role |
|---|---|
| runner, executor | read the gate and noncritical tables |
| `berb run --from-stage` | resolves a stage name to this enum |

## See

- Source: `berb/pipeline/stages.py`
