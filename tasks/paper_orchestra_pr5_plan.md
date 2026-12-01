# PR5 — Structured outline (stage 16 → 17): implementation plan

Date: 2026-12-01. Status: **implemented 2026-12-01, uncommitted** (approved
with the parallel-writer module kept; see Review).
Spec: `tasks/paper_orchestra_implementation_plan.md` §PR5. This file records
what the code actually looks like and where the plan departs from the spec.

## What the code does today (read 2026-12-01)

- Stage 16 (`_paper_writing.py:61-128`): one markdown LLM call, retry once
  with 2x tokens on empty output, else `_default_paper_outline`. Writes
  `outline.md` only. Readers of `outline.md`: stage 17 (`:1531`), stage 14
  FigureAgent (`_analysis.py:712`), contracts (`contracts.py:367,374`).
- Stage 17 puts the **whole** outline into each of its 3 user prompts
  (`:502`, `:576`, `:645`). The `paper_draft` template's `{outline}` sits in
  its *user* field, which `_write_paper_sections` discards (it keeps
  `.system` only), so slicing the outline does not disturb the cached system
  prefix.
- Figures: stage 17 reads the newest `stage-14*/figure_plan_final.json` or
  `figure_plan.json` (dict form: `manifest[*]` with `figure_id`,
  `output_path`/`file_path`, `title`, `caption`, `section`; list form:
  planner entries with the same ids). If neither exists it lists
  `charts/*.png` and asks for "at least 1-2 in Results" (`:2093-2165`).
  Call 3 separately demands ≥2 figures in Results (`:633`).
- Parallel writer: an env-flag branch at `:2352-2389`. `parallel_writer.py`
  stays reachable without it, because `berb/writing/__init__.py` imports it
  and it is also used by the parked `optimization_integration` shim, the
  benchmark suite and 3 test files.
- Reachability: non-allowlisted unreachable LOC is **exactly 686**, the
  ceiling. Any new dead code fails CI.

## Changes

### 1. `berb/writing/paper_plan.py` (new, pure)

- Pydantic v2 models as in the spec: `CitationHint`, `SectionPlan`,
  `RelatedWorkCluster`, `PaperPlan`. All use
  `ConfigDict(frozen=True, extra="ignore")`.
- `PaperPlan.render_markdown()` renders the full outline. Its output becomes
  `outline.md`, so stage 14 and other readers keep working.
- `PaperPlan.slice(headings, figure_files)` renders only the sections whose
  canonical heading (via `_SECTION_TARGET_ALIASES`) is in `headings`. It
  adds the Related Work clusters when `related work` is in `headings`, and
  "embed `![caption](charts/<file>)` here" lines for each section's
  `figure_ids`.
- `call_slices(plan, figure_files) -> tuple[str, str, str]` follows
  stage 17's three calls:
  - Call 1: Title, Abstract, Introduction, Related Work, and the title
    candidates.
  - Call 2: Method, Experiments.
  - Call 3: Results, Discussion, Limitations, Broader Impact, Conclusion.
  - A section that fits no group goes with the previous section, so it is
    never dropped.
- `validate_plan(plan, figure_ids, section_targets) -> (PaperPlan,
  tuple[Finding, ...])` never raises. It:
  - drops unknown `figure_ids`;
  - resets `target_words` that fall outside half to double the canonical
    range;
  - flags exactly one Related Work cluster. This is the subsection-pair
    rule: a lone subsection is a finding, not an error.
- `word_targets(plan) -> dict[str, tuple[int, int]]` returns ±20% around
  each set `target_words`, keyed by canonical heading.
- `berb/integrity/findings.py` gets a new `CheckId.OUTLINE_PLAN =
  "outline_plan"` (the enum is append-only). Its findings are `ADVISORY`.

### 2. Stage 16 (when `writing.outline.structured`)

- Uses a new prompt key `paper_outline_structured` (`json_mode=True`). It
  receives the same inputs plus a stage-14 figure inventory (id, title,
  caption, section).
- `parse_llm_json`, then `PaperPlan.model_validate`. On a validation error
  or a non-object reply, retry once with the error text appended. On a
  second failure, take today's markdown path unchanged.
- Writes `outline.json` (validated plan), `outline.md`
  (`render_markdown()`), and `outline_findings.json` if validation changed
  anything.
- **Stale-file guard (not in spec):** the markdown path deletes any
  `outline.json` left in `stage-16/` by an earlier run. Otherwise a
  `--from-stage PAPER_OUTLINE` re-run with the flag off would feed stage 17
  an old plan.
- New shell helper `_stage14_figure_inventory(run_dir)`, shared with
  stage 17. It reads the same files in the same newest-first order as
  today.

### 3. Stage 17

- If `outline.json` exists and validates, the 3 calls each get their slice
  instead of the full outline. A new kwarg `outline_parts` on
  `_write_paper_sections` holds the slices; the default `None` keeps
  today's behaviour.
- If the plan assigns any figure: the per-section embed lines replace the
  `AVAILABLE FIGURES` / figure-description block. Call 3's "≥2 figures in
  Results" rule becomes "embed the figures the outline assigns to each
  section". The framework-diagram placeholder is unchanged.
- `target_words` override: the slice states the target, and
  `_validate_draft_quality` gets a `word_targets` override, so the
  section-balance check measures against the plan.
- Fails open: an unreadable or invalid `outline.json` means today's path.

### 4. Parallel writer

- Delete the stage-17 env-flag branch and `BERB_EXPERIMENTAL_PARALLEL_WRITER`
  (spec recommendation).
- **Keep `parallel_writer.py`**. It has other importers (parked shim,
  benchmark, tests), and deleting it would widen PR5 into
  `optimization_integration`, which has its own 2026-12-01 park revisit.
  See question 1 below.

### 5. Config, docs, tests

- `OutlineConfig(structured: bool = False)` under `writing.outline`, a
  parser, and the example yaml.
- Tests in `tests/test_paper_plan.py`:
  - schema round-trip (`extra` ignored);
  - `render_markdown` golden test;
  - slice grouping, including an unmatched section;
  - `validate_plan`: bad figure id dropped, absurd `target_words` reset,
    lone cluster flagged;
  - stage 16: structured success, invalid then valid, invalid twice then
    markdown fallback, stale `outline.json` removed;
  - stage 17: a recording fake LLM shows call 2 holds the Method slice and
    not the Results slice, and that figures are embedded per section;
  - config parsing.

## Deviations from the spec

- `all_hints()` is deferred to PR6, its first reader. Citation hints are
  still rendered into each slice ("cite: [dataset] X — paper introducing
  X").
- `validate_plan` returns the cleaned plan as well as the findings. The
  spec says it "drops" ids, which needs a return value.
- The figure-embed replacement and the call-3 rule change are spelled out
  here; the spec only says "replace the heuristic chart injection".

## Questions

1. **Parallel writer scope.** Remove only the stage-17 branch and env flag
   (recommended), or also delete `parallel_writer.py` together with its
   parked `writing_integration` shim, the benchmark method and the 3 test
   files?

## Review

Implemented as planned. Question 1 was answered "keep `parallel_writer.py`":
only the stage-17 branch and its env flag were removed.

- `berb/writing/paper_plan.py`: models, `render_markdown`, `call_slices`,
  `validate_plan`, `word_targets`, `canonical_heading`, `FigureRef`.
  `PaperPlan.slice(headings)` from the spec became `call_slices` (stage 17 is
  its only caller, and it always wants all three slices).
- Stage 16: `_structured_outline` (retry once with the pydantic error,
  capped at 2000 chars) and `_stage14_figure_inventory`. The inventory only
  trusts the FigureAgent manifest entries that carry a `file_path`, or the
  chart files themselves. It skips the planner's list-form
  `figure_plan.json`, which can name figures that were never rendered.
- Stage 17: `_load_outline_plan`; `outline_parts` and `plan_figures` on
  `_write_paper_sections`; `word_targets` on `_validate_draft_quality`. The
  figure list is skipped only when the plan assigns at least one figure.
  Otherwise the old FigureAgent/charts injection runs as before.
- Config `writing.outline.structured`, the example yaml,
  `CheckId.OUTLINE_PLAN`, and the prompt key `paper_outline_structured`.
- Tests: `tests/test_paper_plan.py` (13).
- Gates:
  - ruff clean;
  - mypy shows only the 4 known yaml-stub errors;
  - reachability passes at the 686 ceiling;
  - fast suite 4825 passed. The failures are the 3 known environment
    failures (symlink, Obsidian vault, live Anthropic API) and 4
    PDF-ingestor PermissionErrors that only appear under xdist.
- Not verified against a real LLM.
