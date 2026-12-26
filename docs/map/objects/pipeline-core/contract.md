---
type: object
cluster: pipeline-core
universe: live
status: verified
verified: 2026-12-26 at 017fba8
entity: berb/pipeline/contracts.py
---

# StageContract and CONTRACTS

Per-stage input files, required output files, definition of done, error code, retry cap and `depends_on` (`berb/pipeline/contracts.py`, `StageContract`). The dictionary `CONTRACTS` in the same file is the table everything reads.

## Why this shape

`CONTRACTS` is the single source for both execution order and output validation. Order is derived from `depends_on` by `berb/pipeline/resolution.py`, `resolve_stage_order`, which [[runner]] calls. Validation is in [[executor]]: a DONE stage with a missing or empty `output_files` entry is turned into FAILED, and a missing `input_files` entry fails the stage before it runs.

## Shape

- Only `input_files`, `output_files` and `depends_on` act at run time. `max_retries`, `error_code` and `dod` have no reader in `berb/`, only in `tests/test_berb_contracts.py`, so no retry cap is enforced.
- Two hand-written copies of every contract exist: `CONTRACTS` (live), and the `contract=` and `depends_on=` arguments on each `@register_stage` decorator in `berb/pipeline/stage_impls/`.
- `rebuild_from_registry` would copy the decorator contracts into `CONTRACTS`. It has no caller in `berb/`, `scripts/` or `tests/`, so the decorator copy is not read.
- An input is looked up by file name across all `stage-*` directories, and the copy from the highest stage number wins (`berb/pipeline/_io_helpers.py`, `_find_prior_file`). Within one stage a repair copy ranks above the live directory, which ranks above archived `_vK` copies (`_stage_rank`).
- Stage 16 uses that rule on purpose: it may write merged copies of `candidates.jsonl`, `references.bib` and `targeted_citations.json` that outrank those of stage 4 (`TARGETED_MERGE_FILES`). A re-run of stage 4 removes them through `_drop_targeted_merge`.
- This file also holds the data carriers `ExecutionFeedback`, `SeedValidity`, `SplitEvidence`, `Assumption` and `ExperimentSummary`. They are artifact shapes passed between stages, not part of the contract table.

## Connected to

- **owns:** the `depends_on` graph and the output-file rules.
- **joins:** [[stage]] (keys), [[runner]] (through `resolve_stage_order` and `_build_dag_levels`), [[executor]] (validation), [[stage-impls]] (decorators).
- **looks-like-but-is-not:** the contract on the `@register_stage` decorator (`berb/pipeline/registry.py`, `register_stage`). Editing it changes nothing at run time.

## If you change this

- **Hits:** `output_files`: the stage that writes the file and every later stage that lists it in `input_files`. A mismatch fails the run.
- **Hits:** a file name that two stages both write: every later reader takes the copy with the highest stage number.
- **Hits:** `depends_on`: execution order, which stages run at the same time, and the stage a resumed run starts from ([[checkpoint]]). A stage that reads a file must depend on the stage that writes it; RESULT_ANALYSIS depends on ITERATIVE_REFINE because it reads `selection_bias.json`.
- **Hits:** tests `tests/test_berb_contracts.py`, `tests/test_resolution.py`, `tests/test_resume_pivot.py`.
- **Does not hit:** the decorator's `contract=` and `depends_on=`. Update them too, to keep the two copies aligned, but they have no effect alone.

Checked against the working tree, which had uncommitted edits to `berb/pipeline/_io_helpers.py` and `tests/test_resume_pivot.py`.

## Surfaces

| Surface | Role |
|---|---|
| executor | reads inputs and outputs |
| `berb/pipeline/resolution.py` | reads `depends_on` |
| `berb/pipeline/runner.py`, `_build_dag_levels` | reads `depends_on` |

## See

- Source: `berb/pipeline/contracts.py`
