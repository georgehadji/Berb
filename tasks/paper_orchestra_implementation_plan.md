# Implementation plan — PaperOrchestra-derived improvements

Date: 2026-11-24. Status: **draft, awaiting approval** (CLAUDE.md: verify plan
before implementation). Source proposals: `tasks/paper_orchestra_comparison.md`.
Every file:line below was read in source on this date; nothing was executed.

## 0. Ground rules (apply to every PR)

### 0.1 Architecture constraints

- **No new stages.** The 23-stage list is a public contract (`--from-stage
  PAPER_OUTLINE`, `stages.py`, `contracts.py`). All work lands inside existing
  stage impls (16, 17, 18, 19, 22, 23) and the libraries they call.
- **Stage impls stay thin shells.** Signature unchanged:
  `_execute_X(stage_dir, run_dir, config, adapters, *, llm=None, prompts=None)
  -> StageResult`, registered with `@register_stage` (`pipeline/registry.py:52`).
  Decision logic moves into pure library functions; the stage reads artifacts,
  calls the library, and writes artifacts.
- **Artifacts are the interface.** Readers use `_read_prior_artifact` /
  `_find_prior_file` (`pipeline/_io_helpers.py:25,40`). These search newest
  stage dir first, so a later stage that writes a same-named file **shadows**
  the earlier one for every downstream reader. Every PR that writes a
  same-named artifact must list all of its readers (grep) first.
- **Contracts.** Required outputs stay as they are (`contracts.py:379,387`).
  New files are *extra* artifacts in `StageResult.artifacts`, not new required
  outputs. That way old runs still resume with `--from-stage`.
- **Prompts** go in `berb/prompts.py` `_DEFAULT_STAGES`, as new keys. YAML
  overrides only work for keys that exist (`prompts.py:112`). Call pattern:
  `_get_evolution_overlay` → `pm.for_stage(...)` → `_chat_with_prompt(...)`.
- **Config.** One new frozen dataclass section `RCConfig.writing:
  WritingConfig` (pattern: `field(default_factory=...)` on `RCConfig`
  `config.py:964-999`, parsed in `from_dict` `:1005` via `data.get("writing")
  or {}`). Each PR adds its own nested sub-dataclass. Document it in
  `configs/config.arc.example.yaml`. `validate_config` (`config.py:1227`) only
  checks required fields; confirm in PR1 that unknown keys are tolerated.
  Never add the section to `UNWIRED_CONFIG_SECTIONS` (`:119`). Every field gets
  a reader in the same PR.
- **Ship dark, measure, flip.** Each LLM-cost or behaviour-changing feature
  defaults **off**, except compile repair (it runs on the failure path only).
  The defaults flip in a later PR, once the eval harness (PR3) shows no
  regression.
- **Fail open, as today.** Every new step is wrapped so that a failure falls
  back to current behaviour and writes a finding. That matches
  `graceful_degradation` and the existing try/except-around-integrity
  pattern (`_review.py:399-445`).
- **No new dependencies.** Use: pydantic v2 (core dep), PyMuPDF (`[pdf]`
  extra, guarded import — pattern `web/pdf_extractor.py:26`), and the existing
  `llm/vision.py`, `literature/search.py` and `literature/verify.py`. Not
  thefuzz, json_repair or pdf2image.
- **Gates per PR:** `ruff check`, `ruff format --check` (ruff pinned
  0.15.22), `mypy berb/ --python-version 3.11`, `pytest -m "not slow and not
  e2e and not llm"`, `python scripts/check_reachability.py` (ceiling 686 —
  never raise it). Each new module must be imported from a pipeline path in
  the same PR, or it counts as dead.

### 0.2 Paradigms and patterns used, and why

| Pattern | Where | Why here |
|---|---|---|
| **Functional core, imperative shell** | accept/revert rule, coverage, page budget, anonymity scan, citation F1, edit application | Unit-testable without LLM or files. Stage impls are already the shell. |
| **Immutable value objects** (`@dataclass(frozen=True)`, `StrEnum`) | `ScoreCard`, `RevisionOutcome`, `CoverageReport`, `ErrorContext`… | Matches Berb (`Finding`, `CitationResult`, `ConferenceTemplate`). |
| **Dependency injection of callables** | refinement loop, hint resolver, repair chain | Precedent: discovery loop's injected `TaskExecutor`. Tests pass fakes; no monkeypatching of module globals. |
| **Strategy via `typing.Protocol`** | `FigureCritic`, `LayoutReviewer` | Formalises the duck-typed critic contract already used by `verify_plots` (`plot_verdict.py:90`). Lets mypy check it. |
| **Chain of responsibility** | LaTeX repair: regex fixer → LLM fixer | Keeps `compiler.py` deterministic and LLM-free. |
| **Anti-corruption layer at the LLM boundary** | pydantic `model_validate` on JSON from the LLM | Only untrusted LLM JSON is validated. Internal code passes typed objects. |
| **Integrity `Finding`/`Severity`** for every new check | anonymity, coverage, repair, layout | One reporting vocabulary (`berb/integrity/findings.py`). Stage 22/23 already aggregate it. |

Avoided on purpose:
- New `BaseAgent` subclasses. `BaseAgent._chat` is string-only, so it adds
  nothing here.
- Abstract base classes where a Protocol suffices.
- Un-parking `llm/structured_outputs.py`. Its `response_format=Model` API
  does not exist in `LLMClient` (`client.py:968` only sends `json_object`).
- Async in stage impls. Stage impls are sync; the async ensemble is called
  through `asyncio.run`, as stage 20 does (`_review.py:801-865`).

### 0.3 Corrections to the comparison doc (found while planning)

- The stage-20 threshold is `config.research.quality_threshold or 5.0`
  (`_review.py:658`), so the effective default is **5.0**, not 0.0. The gate
  does bite, but `graceful_degradation=True` turns a failure into
  `decision="degraded"`. Changing either default is a product decision and is
  out of scope here.
- `conserved_tokens` extracts only `\cite{}` keys (`revision_guard.py:81`).
  Berb's markdown drafts cite as `[cite_key]`, so the guard misses dropped
  citations at stage 19. This is fixed in PR1 because PR2 depends on it.
- Seminal-paper rows have no BibTeX entry (`_literature.py:545-558`). Their
  keys are dropped by stage 17's `verified_keys` filter
  (`_paper_writing.py:2165-2219`) whenever `references.bib` exists. This is a
  pre-existing bug, logged as PR10.

---

## PR1 — Groundwork and dead-code removal (no behaviour change)

1. **Delete the dead iteration driver.**
   - Remove `execute_iterative_pipeline` (`pipeline/iterative.py:310-430`),
     `read_quality_score` (`:106`) and `write_iteration_context` (`:122`).
     They have no importers.
   - Keep `_utcnow_iso` (used by `record_decision_history` `:100`) and the six
     helpers `runner.py:26-33` imports.
   - Remove the now-inert `iteration_context.json` consumer in stage 16
     (`_paper_writing.py:77-94`).
   - Update mentions in `docs/integration-guide.md`,
     `docs/ARCHITECTURE_UPGRADE_PLAN.md` and
     `.claude/skills/researchclaw/SKILL.md`.
2. **Ensemble persona selection as public API.**
   - Add `personas: Sequence[ReviewerPersona] | None = None` to
     `AutomatedReviewerEnsemble.__init__` (`review/ensemble.py:286`).
   - Add `def personas_by_id(ids: Iterable[str]) -> tuple[ReviewerPersona,
     ...]` (raises on unknown id).
   - This replaces the `ens._personas = …` workaround.
     `area_chair_decision` already reads `self._personas`, so weights stay
     right.
3. **Promote the fence-tolerant JSON parser.**
   - `review/ensemble.py:38` has the private, fence-stripping
     `_safe_json_loads`; `_helpers.py:127` has a strict one.
   - Move the tolerant one to `berb/pipeline/_helpers.py` as
     `parse_llm_json(text, default)`. Re-export it from ensemble for
     compatibility. PR2, PR5, PR6, PR8 and PR9 all need it (rule of three
     met).
4. **`conserved_tokens` understands `[cite_key]`.**
   - Extend the key regex in `integrity/revision_guard.py` to bracket
     citations (`\[([A-Za-z][\w:-]*\d{4}\w*)\]`, cross-checked against the
     `cite_key` format `lastname<year><keyword>` `literature/models.py:58`).
   - Add tests in `tests/test_integrity_revision_guard.py`.
5. **Outline reaches draft call 3.** Results, Discussion and Conclusion are
   written without the outline (`_paper_writing.py:624-663`). Inject
   `Outline:\n{outline}` as calls 1 and 2 do (`:513`, `:587`). This is a
   one-line fix.
6. **`_chat_with_prompt` accepts images.** *Moved to PR7 (review #2, finding
   G1): it shipped in PR1 with no caller and was removed; PR7 adds it with
   its first caller.*
   - Add `images: Sequence[Path] = ()` to `pipeline/_prompt_helpers.py:139`.
   - When non-empty, build the user message with `llm.vision.image_message`.
   - Drop the images (log once) when `model_supports_vision(model) is False`,
     so text-only models never raise `VisionUnsupportedError`.
   - Needed by PR7 and PR8.
7. **Config skeleton.** Add an empty `WritingConfig` and parse it. Its
   sub-sections arrive with their PRs. Add a test that a config without
   `writing:` loads.

Tests: unit tests for 2, 3, 4 and 6; the existing suite must stay green.
Reachability: net-negative LOC.

**Status: implemented on branch `feat/po-pr1-groundwork`, uncommitted.**
Deviations from the spec above:
- Item 1: `tests/test_cost_accounting.py` did import `execute_iterative_pipeline`; the test that only exercised it was deleted with it. The `{feedback}` prompt variable is kept and passed as `""`.
- Item 7 (empty `WritingConfig`) is **deferred to PR2**: an empty config section has no reader and would be dead config. PR2 adds `writing:` with its first real field.
- `AutomatedReviewerEnsemble._personas` stays a list (default is the shared `REVIEWER_PERSONAS` list).
- Verification: ruff clean, reachability passes, mypy shows only 4 pre-existing missing-`yaml`-stub errors, and the fast suite has 2 failures
  (`test_symlink_escape_rejected`, `test_exporter_missing_vault_path`) plus the PDF-ingestor tests. They are unrelated to these files and not yet confirmed against `main`.

---

## PR2 — Score-gated revision loop (stages 18 → 19)

**Goal.** Make PaperOrchestra's accept/revert refinement work with Berb's
integrity vetoes. It must keep the best version, not the last one.

### 2.1 New pure module `berb/review/refinement.py`

```python
class RevisionOutcome(StrEnum):
    ACCEPTED_IMPROVED = "accepted_improved"
    ACCEPTED_NEUTRAL = "accepted_neutral"
    REJECTED_WORSE = "rejected_worse"           # stop
    REJECTED_DEGRADED = "rejected_degraded"     # equal overall, sub-axes net loss; stop
    REJECTED_INTEGRITY = "rejected_integrity"   # guard veto; continue
    REJECTED_LENGTH = "rejected_length"         # length guard; continue
    SKIPPED_ERROR = "skipped_error"             # LLM/review failure; continue

@dataclass(frozen=True)
class ScoreCard:
    overall: float                       # weighted mean (area_chair_decision)
    dimensions: Mapping[ReviewDimension, float]
    n_real: int

def scorecard(reviews: Sequence[Review], meta: MetaReview) -> ScoreCard: ...

def decide(before: ScoreCard, after: ScoreCard, *, epsilon: float,
           vetoes: Sequence[Finding]) -> RevisionOutcome: ...
```

- **Rule:**
  1. Any BLOCK-severity veto returns `REJECTED_INTEGRITY`.
  2. `after.n_real == 0` returns `SKIPPED_ERROR`.
  3. `Δ = after.overall - before.overall`.
     - `Δ ≥ ε`: `ACCEPTED_IMPROVED`.
     - `Δ ≤ -ε`: `REJECTED_WORSE`.
     - Otherwise, sum the per-dimension gains and losses. If losses exceed
       gains, `REJECTED_DEGRADED`; else `ACCEPTED_NEUTRAL`.
  - This is PaperOrchestra's rule with a noise band ε (default 0.25), because
    LLM review scores jitter. PaperOrchestra effectively uses ε=0.
- **Loop**, with callables injected:

  ```python
  @dataclass(frozen=True)
  class RefinementRound: index: int; outcome: RevisionOutcome; before: ScoreCard; after: ScoreCard | None; findings: tuple[Finding, ...]

  @dataclass(frozen=True)
  class RefinementResult: best_text: str; best_score: ScoreCard; rounds: tuple[RefinementRound, ...]

  def refine(draft: str, baseline: tuple[ScoreCard, Sequence[Review]], *,
             revise: Callable[[str, Sequence[Review]], str],
             review: Callable[[str], tuple[ScoreCard, Sequence[Review]]],
             guard: Callable[[str, str], Sequence[Finding]],
             max_rounds: int, epsilon: float) -> RefinementResult
  ```

  - It stops on `REJECTED_WORSE` or `REJECTED_DEGRADED`, and at
    `max_rounds`.
  - It never returns a text that was rejected.
  - About 60 lines, all pure. Tests use lambdas.

### 2.2 Stage 18 (`_execute_peer_review`, `_review.py:154`)

- When `writing.refinement.enabled` is set:
  1. Run `AutomatedReviewerEnsemble(llm, personas=personas_by_id(cfg.loop_personas))`
     on `paper_draft.md`.
  2. Write `reviews.json`: serialised `Review`s, `MetaReview` and `ScoreCard`.
  3. Render `reviews.md` with `generate_review_report`, so the contract and
     the stage-19 prompt input are unchanged.
- **Fallback:** if the ensemble fails or is disabled, keep the current
  single-prompt markdown path unchanged.
- **Default loop personas:** `reviewer_1` (novelty), `reviewer_3` (rigor) and
  `reviewer_4` (clarity). The stage-20 ensemble keeps all 6.
  - This is a partial hold-out against Goodhart: the loop never optimises
    against the proof checker, the reproducibility reviewer or the
    technical-correctness reviewer.
  - `reviewer_6` costs 8192 tokens per call, which is another reason to keep
    it out of the loop.

### 2.3 Stage 19 (`_execute_paper_revision`, `_review.py:239`)

- **Refactor first, no behaviour change.**
  - Extract today's body (`:248-445`) into `_revise_once(draft, reviews_text,
    *, llm, pm, run_dir, draft_quality) -> tuple[str, tuple[Finding, ...]]`.
  - It keeps the prompt assembly, the token bump, the length guard (returning
    `REJECTED_LENGTH` instead of silently substituting the draft), the
    `AntiAIEncoder`, and the guard findings.
  - The existing stage-19 tests must pass unchanged
    (`tests/test_stage_paper_revision_guard.py`).
- **When enabled:**
  - Run `refine(draft, baseline_from(reviews.json), revise=…, review=…,
    guard=…)`.
  - `revise` wraps `_revise_once`. Each round's directives are that round's
    reviews' `weaknesses` and `questions_for_authors`, plus the existing
    `draft_quality.json` `revision_directives`. They are fed in through the
    existing `reviews=` template variable (`:309-317`).
  - `review` wraps the persona-subset ensemble.
  - `guard` produces the vetoes:
    - `conserved_tokens` with a dropped citation key is promoted to BLOCK for
      the loop only (config `veto_on_dropped_citations: true`).
    - Dropped numbers stay WARN.
    - Claim-strength drift stays ADVISORY. It is LLM-judged and too noisy to
      veto.
  - Write `paper_revised.md` (best text), plus `revision_log.json` (rounds)
    and `revision_findings.json` (union).
- **Reviewer model.** If `writing.refinement.reviewer_model` is set, the
  ensemble's `chat` calls pass `model=` to reduce self-preference bias. This
  needs a `model` kwarg threaded through `_generate_review` (`ensemble.py:585`).
- **Cost bound:** `baseline (3 reviews) + max_rounds × (1 revision + 3
  reviews)`. Defaults: `max_rounds=2`, so 7 calls plus 2 revisions.
  - The ensemble's `cached_prefix` (`cache_ttl="1h"`) amortises the persona
    system prompts.
  - The paper text changes every round, so there is no cache win on the body.

### 2.4 Config

```python
@dataclass(frozen=True)
class RefinementConfig:
    enabled: bool = False
    max_rounds: int = 2
    epsilon: float = 0.25
    loop_personas: tuple[str, ...] = ("reviewer_1", "reviewer_3", "reviewer_4")
    reviewer_model: str = ""
    veto_on_dropped_citations: bool = True
```

### 2.5 Tests

- **`decide` truth table:** every outcome, the ε boundary, and the
  sub-axis tie.
- **`refine` with fake callables:** stops on worse, keeps best across
  improve→worse, a veto does not stop the loop, `SKIPPED_ERROR` on
  `n_real=0`.
- **Stage-level:** extend the `_SequencedFakeLLMClient` pattern from
  `test_stage_paper_revision_guard.py`, with a fake ensemble swapped in as
  `TestQualityGateEnsembleVeto` does (`test_berb_executor.py:2124`).
- Disabled path: byte-identical output to today.

### Status

**Implemented, uncommitted** (same branch as PR1). Deviations from the spec:
- `berb/pipeline/stage_impls/_refinement.py` holds the stage glue (ensemble build, `reviews.json` round trip, guard, `run_refinement_loop`); `_review.py` stays thin.
- Stage 19's body is wrapped in a nested `_revise_once(draft, reviews, *, strict)`; legacy path calls it once, byte-identical when `writing.refinement.enabled` is false.
- `RevisionRejected` is named `RevisionRejectedError` (ruff N818).
- A vetoed candidate skips the re-review call; the dropped-citation veto uses `known_keys` from `references.bib`.
- `reviewer_model` is a `model=` ctor argument on `AutomatedReviewerEnsemble`.
- `experiment/visualize.py` now reads `stage-19/revision_log.json` (review finding #3).

### 2.6 Not in scope

Any change to stage 20 gate semantics, `quality_threshold` or
`graceful_degradation`.

---

## PR3 — Paper-quality eval harness (`berb eval`)

**Goal.** Make PRs 2 and 4-9 measurable, and decide default flips from data.

### 3.1 Location

- `berb/benchmarks/evaluation_framework.py` (`BerbBenchmarkFramework`,
  PRBench/DRACO/Math scores) targets code and maths benchmarks. Read it fully
  at the start of the PR.
- If nothing in it fits paper-vs-paper comparison, add
  `berb/benchmarks/paper_quality.py` beside it. Do not grow the existing class.
- Reachable via a new CLI subcommand: `eval_p = sub.add_parser("eval")` near
  `cli.py:1415`, `cmd_eval(args) -> int`, and a ladder branch at `:1427-1470`.
- Confirm `check_reachability.py` treats `cli.py` subcommands as reachable.

### 3.2 Components

- **Deterministic metrics (pure, run in CI):**
  - `citation_prf(generated: Sequence[RefId], reference: Sequence[RefId],
    p0: frozenset[RefId]) -> CitationScore(precision, recall, f1, p0_recall,
    p1_recall)`.
  - `RefId` resolution order: DOI, then arXiv id, then normalised title with
    `title_similarity ≥ 0.80` (`verify.py:159`). Reuse `parse_bibtex_entries`
    (`verify.py:135`).
  - `coverage_report` is shared with PR4.
- **LLM P0/P1 classifier** for reference bibliographies: temperature 0,
  cached on disk under `~/.cache/berb/eval/`, `@pytest.mark.llm`.
- **Pairwise judge.**
  - `sxs(a_md, b_md, *, llm, criteria) -> SxSResult`.
  - It runs **both orders**. A win counts only when both orders agree;
    otherwise it is a tie. The position-flip rate is recorded as a bias
    statistic.
  - The prompt says: arbitrary order, do not reward length; scientific depth,
    evidence, clarity, citation use.
  - Judge model: `--judge-model`, which must differ from the writer's model,
    or the run warns.
- **Literature-review rubric.** Skeptical 0-100 on six axes with score caps:
  coverage, relevance, critical analysis, positioning, organisation, citation
  rigor. Written fresh; PaperOrchestra's prompt is not copied.
- **A/B runner.**
  - `berb eval ab --runs <run_dir>... --config-a a.yaml --config-b b.yaml
    --from-stage PAPER_OUTLINE`.
  - It copies each frozen run dir twice and re-executes stages 16-22 under
    each config, through the existing `--from-stage` machinery.
  - It then emits `eval_report.json` and `eval_report.md`: SxS win/tie/loss
    with Wilson intervals, citation metrics, stage-20 ensemble scores, and LLM
    cost per arm (from `token_tracking`).
- **Corpus.**
  - Phase A: 5-10 frozen Berb runs (stages 1-15 artifacts) checked in under
    `tests/fixtures/paper_eval/` (size-capped) or pointed to by path.
  - Phase B (optional): arXiv papers reverse-engineered into stage-14/15
    artifacts, for ground-truth citation F1. PaperWritingBench is not
    released.

### Status (implemented, committed `0f9af7d`)

- Shipped: `berb/benchmarks/paper_quality.py` (`citation_prf` with P0/P1 recall, DOI > arXiv > title
  matching, order-swapped `sxs` judge, Wilson summary) and `berb eval citations|sxs [--dry-run]`.
- Deferred: LLM P0/P1 classifier, literature-review rubric, `berb eval ab` re-execution runner,
  frozen-run corpus. The metrics and judge are the parts every later PR needs; the A/B runner
  needs a frozen corpus decision first.
- `berb.assessor` NOT deleted (open decision, revisit date is 2026-12-01).

### 3.3 Assessor decision

- `berb.assessor` is up for revisit on **2026-12-01** (strike 1,
  `.reachability-allowlist:127`).
- Recommendation: **delete** it at the revisit. The harness occupies "paper
  comparison" and the ensemble occupies multi-dimensional scoring, so its
  un-park condition will never be met.
- Remove `quality_assessor` from `UNWIRED_CONFIG_SECTIONS` and the
  `QualityAssessorConfig` (`config.py:887`) in the same change.

### 3.4 Tests

- Pure-metric unit tests.
- An SxS order-swap aggregation test with a fake judge.
- A CLI smoke test with `--dry-run`.

---

## PR4 — Related Work grounded in abstracts and cards, plus a coverage directive

### 4.1 New pure module `berb/writing/reference_digest.py`

```python
@dataclass(frozen=True)
class ReferenceDigest:
    cite_key: str
    title: str
    first_author: str
    year: int
    venue: str
    gist: str
    source: Literal["card", "abstract", "none"]

def build_digests(candidates: Sequence[Mapping], cards: Mapping[str, Mapping],
                  verified_keys: frozenset[str], *, gist_chars: int) -> tuple[ReferenceDigest, ...]
def parse_card_md(text: str) -> Mapping[str, str]   # stage-06 card sections
```

- **Gist priority:**
  1. The stage-06 card's `Findings` and `Method`. Cards live at
     `stage-06/cards/<id>.md` with `## Cite_Key` (`_literature.py:1123-1136`).
     LLM cards may lack `cite_key`, so fall back to a normalised-title match
     (`search._normalise_title` `:412`).
  2. The candidate's `abstract`, truncated at a sentence boundary.
  3. Nothing.
- Stub abstracts (`"Foundational paper on …"`, seminal rows) count as none.

### 4.2 Stage 17

- In the `cite_lines` builder (`_paper_writing.py:2192-2218`), append
  ` | GIST: {gist}` per line **for call 1 only**.
- This needs `citation_instruction` split into a base (calls 2 and 3) and a
  grounded variant (call 1). `_write_paper_sections` (`:336`) gains a
  `related_work_instruction: str` kwarg.
- **Budget:** `gist_chars=500` × at most 40 refs ≈ 20k chars, about 5k
  tokens. It is capped by `writing.related_work.max_digest_refs`.
- Prompt change in call 1: "Each Related Work paragraph must contrast at
  least 2 cited works using their GIST, and end with how they differ from our
  method." This replaces the current count-only instruction (`:2236-2238`)
  with a config-driven count.

### 4.3 Coverage directive (pure core, in `berb/writing/reference_digest.py`)

- `coverage_report(draft_md, shortlist_keys, *, section="Related Work") ->
  CoverageReport(unique_cited, rw_cited, shortlist_ratio, unused:
  tuple[str, ...])`.
- It parses `[cite_key]` with the PR1 regex.
- In `_validate_draft_quality` (`:757-1098`), append to
  `revision_directives` when `shortlist_ratio <
  writing.related_work.min_shortlist_coverage` (default 0.5) or
  `rw_cited < min_related_work_cites` (default 15). Example directive:
  `"Related Work cites 9 works; cite at least 15. Unused relevant works:
  [k1], [k2], …"` (top 10 by stage-5 `relevance_score`).
- Stage 19 already turns these directives into "MANDATORY QUALITY FIXES"
  (`_review.py:289-301`), and with PR2 the loop rechecks them.
- **Coverage is a directive, never a gate.**

### 4.4 Config and tests

- `RelatedWorkConfig(grounded: bool = False, gist_chars: int = 500,
  max_digest_refs: int = 40, min_shortlist_coverage: float = 0.5,
  min_related_work_cites: int = 15)`.
- Tests: card parsing (with and without `Cite_Key`), digest priority, stub
  detection, coverage maths, and the directive text.

### Status (implemented 2026-12-01, uncommitted)

Shipped:

- `berb/writing/reference_digest.py`, a pure module:
  - `parse_card_md`, `index_cards`, `build_digests`, `digest_block`;
  - `section_body`, `coverage_report`, `coverage_directives`.
- Stage 17 shells in `_paper_writing.py`:
  - `_related_work_digest_block` and `_coverage_directives`, both fail open;
  - a `related_work_instruction` kwarg on `_write_paper_sections`, used by
    call 1 only;
  - an `extra_directives` kwarg on `_validate_draft_quality`.
- Config:
  - `RelatedWorkConfig` under `writing.related_work`;
  - a documented `writing:` section in `configs/config.arc.example.yaml`
    (PR2 had left `refinement` undocumented).
- `revision_guard._bracket_cite_keys` is now public as `bracket_cite_keys`,
  so coverage parses citations the same way the guard does.
- Tests: `tests/test_reference_digest.py` (12).

Deviations from 4.1–4.4:

- `ReferenceDigest` drops `first_author`, `year` and `venue`. The
  `cite_lines` list already shows them; the digest carries only key, title,
  gist and source.
- `citation_instruction` is not split into two variants. Call 1 instead
  gets a separate `REFERENCE DIGESTS` block with the contrast rules, so
  calls 2 and 3 and the cached system prefix stay byte-identical.
- The count-only instruction stays, with its "15" now read from
  `min_related_work_cites`.
- A second flag, `coverage: bool = False`, was added. The coverage directive
  changes stage-19 behaviour, so under "ship dark" it needs its own switch
  separate from `grounded`.
- Unused-work order comes from stage-5 `relevance_score`. Shortlist rows
  without a `cite_key` are mapped through the candidate titles, and keys
  that failed pre-verification are excluded.

---

## PR5 — Structured outline (stage 16 → 17)

### 5.1 Schema, new module `berb/writing/paper_plan.py`

- Pydantic v2, `model_config = ConfigDict(frozen=True, extra="ignore")`.
  It sits at the LLM boundary and is also the domain type, so there is no
  duplicate dataclass.

```python
class CitationHint(BaseModel):
    kind: Literal["dataset", "baseline", "metric", "method", "background"]
    name: str
    description: str = ""          # "paper introducing X"
    year_hint: int | None = None

class SectionPlan(BaseModel):
    heading: str
    goal: str
    bullets: list[str]
    figure_ids: list[str] = []     # must exist in stage-14 figure_plan
    table_ids: list[str] = []
    citation_hints: list[CitationHint] = []
    target_words: int | None = None

class RelatedWorkCluster(BaseModel):
    name: str
    limitation_hypothesis: str
    bridge_to_ours: str
    queries: list[str] = []

class PaperPlan(BaseModel):
    title_candidates: list[str]
    sections: list[SectionPlan]
    related_work: list[RelatedWorkCluster]
    def render_markdown(self) -> str: ...
    def slice(self, headings: Iterable[str]) -> str: ...
    def all_hints(self) -> list[CitationHint]: ...
```

- **Decision: figures are referenced, not planned.**
  - Berb's figures are data-grounded and are produced at stage 14, before the
    outline.
  - The outline prompt receives the stage-14 figure list (same lookup as
    `_paper_writing.py:2019-2051`) and assigns `figure_ids` to sections.
  - `validate_plan(plan, figure_ids, section_targets) -> tuple[Finding, ...]`
    (pure) drops unknown figure ids and enforces the subsection-pair rule. It
    returns findings and never raises.
  - This respects stage order. There is no FigureAgent re-run.

### 5.2 Stage 16

- When `writing.outline.structured` is set:
  - Use new prompt key `paper_outline_structured` (`json_mode=True`), then
    `parse_llm_json`, then `PaperPlan.model_validate`.
  - On a validation error, retry once with the pydantic error text appended.
- **Outputs:**
  - `outline.json`, and `outline.md = plan.render_markdown()`. This keeps the
    contract (`output_files=("outline.md",)`) and every existing reader.
  - `outline_findings.json` when validation dropped anything.
- On a second failure, use the current markdown path unchanged.

### 5.3 Stage 17

- If `outline.json` exists, each draft call gets `plan.slice(...)` for its own
  sections instead of the whole outline:
  - Call 1: Title, Abstract, Intro, Related Work, plus `related_work`
    clusters.
  - Call 2: Method, Experiments.
  - Call 3: Results through Conclusion.
- `figure_ids` per section are turned into "embed these figures here"
  instructions, and replace the heuristic chart injection where present.
- `target_words` overrides `SECTION_WORD_TARGETS` when set.

### 5.4 Parallel writer

- `ParallelSectionWriter` (`writing/parallel_writer.py`) gets
  `{"outline_text": …}` but reads `outline["sections"]`, so it silently
  ignores the outline (`_paper_writing.py:2297`). It also ignores citations
  and figures.
- Recommendation: **delete the experimental path** and its env flag. Bring
  back parallel writing later only if PR3 shows sequential calls are the
  bottleneck. PR5's per-section slices make that easy.
- This is a user decision; see §Decisions.

### 5.5 Config and tests

- `OutlineConfig(structured: bool = False)`.
- Tests:
  - Schema round-trip.
  - `render_markdown` golden test.
  - `validate_plan` drops a bad figure id.
  - Stage 16 retries on invalid JSON, then falls back.
  - Stage 17 slices per call (assert prompt contents through a recording
    fake LLM).

### Status (implemented 2026-12-01, uncommitted)

See `tasks/paper_orchestra_pr5_plan.md` for the as-built plan, deviations
and verification. Decision 3: the stage-17 parallel-writer branch and
`BERB_EXPERIMENTAL_PARALLEL_WRITER` are removed. `parallel_writer.py` stays,
because it still has other importers.

---

## PR6 — Targeted citation resolution (stage 16, needs PR5)

### 6.1 Pure core and injected I/O in `berb/literature/targeted.py`

```python
@dataclass(frozen=True)
class ResolvedHint:
    hint: CitationHint
    paper: Paper | None
    status: VerifyStatus
    similarity: float

def resolve_hints(hints: Sequence[CitationHint], *,
                  propose_titles: Callable[[Sequence[CitationHint]], Sequence[str | None]],
                  search: Callable[[str], Sequence[Paper]],
                  min_similarity: float = 0.80) -> tuple[ResolvedHint, ...]
```

1. **One batched LLM call** (`propose_titles`) maps every hint to its
   canonical paper title, or `null` if unknown, at temperature 0. This is
   cheaper than one LLM call per hint, as PaperOrchestra does.
2. For each title, call `search(title)`: `search_papers(title, limit=3)`
   (`search.py:157`), not the multi-query variant, which sleeps 1.5 s.
3. **Accept only if** `title_similarity(proposed, found.title) ≥ 0.80`, and
   `|year - year_hint| ≤ 1` when both are known.
   - Metadata comes **only** from the API `Paper`, never the LLM. This is
     Berb's stricter threshold; do not adopt PaperOrchestra's fuzzy >70.
4. Cap at `writing.targeted_citations.max_hints` (default 20). Dedupe against
   existing candidates by normalised title.

### 6.2 Stage 16 shell (after the outline)

- Resolve, then write **merged full sets** into `stage-16/`:
  `candidates.jsonl` (stage-4 rows plus new rows with `source="targeted"`),
  `references.bib` (stage-4 bib plus `p.to_bibtex()`), and
  `targeted_citations.json` (all `ResolvedHint`s, including misses).
- **Shadowing check.** Before merging, grep every `_read_prior_artifact(...,
  "candidates.jsonl" | "references.bib")` reader in stages 17-23. They will
  now get the stage-16 set. That is intended (one consistent set), but each
  reader must be confirmed.
- Stage 23 re-verifies everything, including retraction screening, so new
  entries get the same scrutiny as stage-4 ones.
- Hint names are also added to the coverage `shortlist_keys` (PR4), so unused
  P0 references produce directives.

### 6.3 Config and tests

- `TargetedCitationConfig(enabled: bool = False, max_hints: int = 20)`.
- Tests:
  - `resolve_hints` with fake propose/search: below threshold → miss, year
    mismatch → miss, `None` title → miss, dedupe.
  - The merge helper is byte-stable for an unchanged input.

### Status (implemented 2026-12-01, uncommitted)

See `tasks/paper_orchestra_pr6_plan.md` for the as-built plan, the shadowing
audit, deviations and verification. In short:

- `ResolvedHint` carries an `outcome` rather than a `VerifyStatus`.
- `CitationHint` gains a `cite_key`, so the outline names the key.
- The search skips arXiv because `search_papers` sleeps per source.
- Stage 16 merges into the newest pre-stage-16 copies only.

---

## PR7 — Vision in the figure path

### 7.1 Formalise the critic contract (`experiment/plot_verdict.py`)

```python
class FigureCritique(Protocol):
    is_acceptable: bool
    overall_score: float
    issues: tuple[str, ...]
    confidence: float

class FigureCritic(Protocol):
    async def analyze_figure(self, figure_path: Path, paper_context: str = "") -> FigureCritique: ...
```

`PixelPlotCritic` and `VLMPlotCritic` already conform. Type
`verify_plots(critic=...)` with it.

### 7.2 CriticAgent (`agents/figure_agent/critic.py:22`)

- Add `vision_critic: FigureCritic | None = None` to `__init__`.
- In `_review_figure` (`:131-174`), when it is present and the render
  succeeded, call `asyncio.run(vision_critic.analyze_figure(output_path,
  context))` **instead of** dimension 3, `_check_visual_quality` (`:326`).
  That check reviews script source and costs one LLM call; the vision check
  replaces it, so the call count does not grow.
- Map the critique to issue dicts `{type: "visual_vlm", severity: "critical"
  if not is_acceptable and confidence ≥ 0.6 else "warning", message}`.
  These are the shape the existing loop already feeds back to CodeGen
  (`orchestrator.py:433-444`, `codegen.py:436-473`), so no loop change is
  needed.
- **Wiring:** `FigureOrchestrator.__init__` gains `vision_critic=None` and
  passes it down. `_analysis.py:696` builds `VLMPlotCritic(llm,
  model=cfg.experiment.figure_agent.vision_model)` when that field is set.
  This is the same field stage 12 uses (`_execution.py:488`), so there is one
  knob and no new config.

### 7.3 Figures to the writer

- When `writing.figures.pass_images_to_writer` is set, draft call 3
  (Results) passes up to 6 chart PNGs through an `images=` parameter on `_chat_with_prompt`, which this PR adds (PR1 item 6).
  - Files are taken from `figure_plan` order and filtered by
    `encode_image`'s 5 MB and type limits.
  - The prompt says: "describe only what the images show; numbers must come
    from the provided tables".
- If the writer model is text-only, this is skipped with a log line.

### 7.4 Tests

- A fake `FigureCritic` with `is_acceptable=False` yields a critical issue
  and a CodeGen retry.
- Without a critic, the dimension-3 path is unchanged.
- The image-passing test uses a recording fake LLM.

---

## PR8 — Per-venue page limits and a vision layout pass (stage 22)

### 8.1 Templates (`templates/conference.py:20`, frozen dataclass)

- Add `page_limit: int = 0` (0 means unknown, so no check) and `anonymous:
  bool = True`. Both are defaulted, so the field order stays valid.
- Set the limits per instance (`:125-296`). **Verify each against the
  current call for papers before merging.** Expected main-text limits:
  NeurIPS 9, ICML 8, ICLR 9 or 10 depending on the year. `GENERIC` stays 0.

### 8.2 Count body pages, not total pages

- Today `check_compiled_quality` counts all pages, including references.
- `markdown_to_latex` (`templates/converter.py:52`) emits
  `\label{berb:refs-start}` just before `\bibliography`.
- New pure `body_pages(aux_text) -> int | None` parses
  `\newlabel{berb:refs-start}{{…}{N}…}`.
- `check_compiled_quality(tex_path, *, page_limit)` adds
  `body_page_count` and `over_limit_pages` to `QualityCheckResult`
  (`compiler.py:450`).
- Replace the hard-coded `_page_limit = 10` (`_export.py:1497`) with
  `template.page_limit`.

### 8.3 Layout review (Strategy `LayoutReviewer`, new `berb/templates/layout_review.py`)

1. **`render_pages(pdf, *, dpi=80, max_pages=12) -> list[Path]`.**
   PyMuPDF `page.get_pixmap(dpi=…)` with a guarded import; it returns `[]`
   when fitz is missing.
2. **`VisionLayoutReviewer.review(pages, guidelines) -> tuple[LayoutIssue,
   ...]`.** One multimodal call with all page images, JSON
   `[{page, element, issue, fix_hint}]`.
3. **`apply_layout_fixes(tex, issues, *, llm) -> TexEdits`.**
   - The LLM returns search/replace edits `[{find, replace}]`, never a full
     file, limited to float, size and placement commands.
   - Pure `apply_edits(tex, edits)` applies an edit only if `find` occurs
     exactly once.
4. **Accept only if** it recompiles successfully, `text_preserved(before,
   after) ≥ 0.995`, `conserved_tokens` finds no dropped numbers or cite keys,
   and the body page count did not grow. Otherwise keep the original.

- `text_preserved` (pure) strips LaTeX commands and compares word multisets.

### 8.4 Over-limit handling

- When `writing.layout.auto_trim` is set (default off), make one condense
  pass on `paper_final.md`:
  - Directive: "reduce sections X, Y by N words". The longest sections are
    picked; the overflow ratio sets N.
  - Re-convert and recompile. Accept under the same preservation and
    conserved-token rules, plus the requirement that body pages decrease.
- Otherwise, report `over_limit_pages` in `compilation_quality.json`. In
  `integrity.mode == "submission"`, that becomes a BLOCK finding.

### 8.5 Outputs and wiring

- Output `layout_review.json`.
- Runs after a successful compile at `_export.py:~1300`, before the quality
  check at `:1470`.
- The text-only `_review_compiled_pdf` (`_paper_writing.py:1101`, which reads
  the `.tex`) stays. It reviews content; this reviews layout.

### 8.6 Config and tests

- `LayoutConfig(review: bool = False, auto_trim: bool = False, dpi: int =
  80, max_pages: int = 12)`. The vision model is the client's primary model;
  if that model is text-only, the step is skipped.
- Tests:
  - `body_pages` on a fixture `.aux`.
  - `apply_edits` uniqueness.
  - `text_preserved` thresholds.
  - Reviewer with a fake LLM.
  - Real compile only under a `skipif(no pdflatex)` marker. Mirror the
    existing compiler-test skip pattern.

---

## PR9 — LLM compile-error repair (stage 22 failure path)

### 9.1 Chain of responsibility (new `berb/templates/latex_repair.py`)

```python
@dataclass(frozen=True)
class ErrorContext:
    message: str
    line_no: int | None
    snippet: str

def extract_error_contexts(log_text: str, tex_text: str, *, window: int = 3) -> tuple[ErrorContext, ...]
    # pure: pairs each "!" line with its following "l.NNN" line — _parse_log (compiler.py:421) drops line numbers

def llm_repair(tex: str, contexts: Sequence[ErrorContext], *, llm) -> TexEdits
def repair_and_compile(tex_path: Path, *, llm, attempts: int = 2) -> RepairResult
```

- The regex stage is the existing `fix_common_latex_errors` inside
  `compile_latex` (`compiler.py:217`), which already runs first.
- `repair_and_compile` runs only after `compile_latex` returns
  `success=False`. Each attempt:
  1. Read the full `<stem>.log`. `log_excerpt` is only the last 2000
     characters.
  2. `extract_error_contexts`.
  3. `llm_repair` returns search/replace edits around the error lines.
  4. `apply_edits`, the same function as PR8.
  5. `compile_latex(max_attempts=1)`.
- **Keep an edit only if** errors strictly decrease, `text_preserved ≥
  0.99`, and `conserved_tokens` finds nothing dropped.
- **`compiler.py` stays LLM-free.**

### 9.2 Wiring

- At `_export.py:1507-1522`: call it before the `% WARNING: Compilation
  failed` fallback, and on success continue down the normal success path.
- Write `latex_repair.json`, with the edits and the error counts per attempt.

### 9.3 Config and tests

- `CompileRepairConfig(enabled: bool = True, attempts: int = 2)`. It is on
  by default because it only runs when compilation already failed, and with
  the guards it can only make output better.
- Tests:
  - `extract_error_contexts` against real log fixtures (undefined control
    sequence, missing `$`, unbalanced environment).
  - Edit application.
  - Error count not decreasing leads to revert (fake compiler injected).

---

## PR10 — Small fixes

1. **Anonymity guard**, new `berb/integrity/anonymity.py`. A pure
   `scan(tex, *, authors, template) -> tuple[Finding, ...]` that flags:
   - non-"Anonymous" `authors` when `template.anonymous` is set;
   - an Acknowledgements section;
   - non-anonymised repository URLs (`github.com/<user>`, other than
     `anonymous.4open.science`);
   - `pdfauthor` or `pdfinfo` metadata;
   - first-person self-citation phrases ("our previous work [k]").

   Severity is WARN in `draft` and BLOCK in `submission`/`strict`
   (`IntegrityConfig.mode`, `config.py:354`). In submission mode the
   Acknowledgements section is auto-stripped. It runs in stage 22 after
   `markdown_to_latex`.
2. **Year check in verification.** In `verify_by_title_search`
   (`verify.py:575`), downgrade VERIFIED to SUSPICIOUS when both years are
   known and differ by more than 1. Add tests.
3. **Seminal rows get BibTeX.** In stage 4, emit `to_bibtex()` for seminal
   rows (`_literature.py:545-558`), so `verified_keys` stops dropping them.
   Stage 17's verification then checks them like any other entry.
4. **Stage 23 / deliverable consistency.** Stage 23 prunes the bib into
   `references_verified.bib` but never recompiles `paper.tex`
   (`_citations.py:670-706`).
   - First read `pipeline/packaging.py` to see which `.bib` and `.pdf` ship.
   - If they are mismatched, stage 23 removes `\cite` of pruned-but-cited
     keys, recompiles into `stage-23/paper.pdf`, and packaging prefers
     stage 23.
   - If they already match, close this as not-a-bug.

---

## Sequencing and dependencies

```
PR1 ─┬─> PR2 ─┐
     ├─> PR3 ─┼─> (default flips, data-driven)
     ├─> PR4 ─┤
     ├─> PR5 ──> PR6
     ├─> PR7
     ├─> PR8 ──> PR9   (share apply_edits / text_preserved)
     └─> PR10
```

- Recommended order: PR1, PR2, PR3, PR4, PR5, PR6, PR7, PR8, PR9, PR10.
- PR3 should land before any default flip. PR2's shipped default is off,
  then PR3 measures it.
- PR8 and PR9 share `apply_edits` and `text_preserved`. Whichever lands first
  puts them in `berb/templates/tex_edits.py`.
- **Independent once PR1 has landed:** PR3, PR4, PR7, PR10, and the PR8/PR9
  pair. These touch disjoint files, except that `_paper_writing.py` is shared
  by PR1.5, PR4, PR5 and PR7. Serialise those.

## Default-flip criteria (after PR3)

Flip a feature's default to on when, on at least 8 corpus runs:
- the SxS win rate is ≥ 55%, with the loss rate below the win rate and the
  Wilson lower bound > 0.45;
- there is no new BLOCK finding (integrity, citations, anchors);
- cost grows by no more than the per-feature budget: PR2 ≤ +40% stage
  16-22 tokens, PR4 ≤ +10%, PR7 ≤ +15%, PR8 ≤ +10%.

## Risks

| Risk | Mitigation |
|---|---|
| Loop overfits its own reviewers (Goodhart) | Loop personas are a subset; stage 20 uses all 6; optional separate `reviewer_model`; PR3 SxS judge is external |
| Review-score noise causes random walk | ε band, integrity vetoes, best-version tracking, ≤2 rounds |
| Revision drops citations or numbers | PR1 bracket-key fix plus loop-only BLOCK veto on dropped cite keys |
| Stage-16 merged bib shadows stage 4 for unexpected readers | Mandatory reader grep in PR6; stage 23 re-verifies everything |
| Vision calls on text-only models | `model_supports_vision` check before attaching; `LLMClient` already refuses catalogued text-only models |
| LaTeX edits alter content | Edits only; unique-match application; `text_preserved` plus `conserved_tokens`; revert otherwise |
| Reachability ceiling | Every module is imported from a stage or the CLI in its PR; PR1 and the assessor deletion free LOC |
| Cost creep | Everything costly is off by default; eval report includes per-arm cost |

## Decisions needed from you

1. **Ship-dark policy.** All features off by default except compile repair,
   then flipped after PR3 data. (Recommended.)
2. **`berb.assessor`.** Delete at its 2026-12-01 revisit. (Recommended.)
   The alternative is to un-park it as the harness's home.
3. **Experimental parallel writer** (`BERB_EXPERIMENTAL_PARALLEL_WRITER`).
   Delete it: it ignores the outline, citations and figures. (Recommended.)
   The alternative is to rewire it onto `PaperPlan` in PR5.
4. **Separate reviewer model for the loop.** Optional, but recommended when
   the provider offers two strong models.
5. **Page limits.** Confirm the per-venue numbers in §8.1 from current calls
   for papers, and decide whether over-limit is BLOCK in submission mode.

## Out of scope

- Changing `quality_threshold` or `graceful_degradation` defaults.
- New stages.
- PaperOrchestra's "never state limitations" rule.
- Its "benign reviewer" persona.
- Google Search grounding as a literature source.
- Copying PaperOrchestra prompts verbatim.

## Review

(fill in after implementation)
