# PaperOrchestra branch review #2 — fix plan

Source: `/code-review high` on `feat/po-pr1-groundwork` (PR1 + PR2 + PR3-core),
2026-12-01. Ten findings: 4 important, 6 nits. This plan fixes all ten on the
same branch, one commit per group below.

Architecture rules the fixes follow:

- **The pure core stays pure.** `berb/review/refinement.py` and
  `berb/benchmarks/paper_quality.py` take no I/O. Stage glue lives in
  `stage_impls/_refinement.py`, and CLI glue in `cli.cmd_eval`.
- **Fail open in stages, fail fast in config.** Runtime errors fall back to
  the single pass, but a bad config value is a `validate_config` error and
  never shows up at stage 18.
- **No new modules and no new dependencies.** The reachability ceiling stays
  at 686.
- **A test for every fix.** Each one gets a regression test in the test file
  that already covers that module.

---

## Group A — citation matching (`berb/benchmarks/paper_quality.py`)

### A1. arXiv ids taken from non-arXiv DOIs and URLs (important) — line 23

**Cause:** `_RE_ARXIV` is unanchored, and `_arxiv_id` scans `url` and `doi`
for any `NNNN.NNNNN`. So `10.1145/2939672.2939785` becomes `9672.29397`.

**Fix:** read the id only from sources that really are arXiv, with an
anchored pattern.

```python
_ARXIV_ID = r"(?<![\d.])(\d{4}\.\d{4,5})(?:v\d+)?(?![\d.])"
_RE_ARXIV_BARE = re.compile(rf"^(?:arxiv:)?{_ARXIV_ID}$", re.IGNORECASE)  # eprint / arxiv fields
_RE_ARXIV_URL = re.compile(rf"arxiv\.org/(?:abs|pdf)/{_ARXIV_ID}", re.IGNORECASE)
_RE_ARXIV_DOI = re.compile(rf"^10\.48550/arxiv\.{_ARXIV_ID}$", re.IGNORECASE)
```

`_arxiv_id(entry)` tries `eprint` and `arxiv` against the bare pattern,
`url` against the URL pattern, and the normalised `doi` against the DOI
pattern. It returns the first hit, or `""`.

Old-style ids such as `hep-th/9901001` stay out of scope. Note that in a
one-line comment.

**Tests** (`tests/test_paper_quality.py`):

- The XGBoost DOI gives `arxiv == ""`.
- An ACM `url` gives `""`.
- `doi=10.48550/arXiv.1706.03762` gives `1706.03762`.
- `eprint=arXiv:1512.03385v2` gives `1512.03385`.

### A2. A DOI mismatch is final, with no fallback (important) — line 93

**Cause:** when both refs have a DOI, `same_paper` returns `a.doi == b.doi`,
so a preprint and its venue version never match.

**Fix:** an identifier can confirm a match but never veto one. A mismatch
falls through to the next identifier and then to the title.

```python
def same_paper(a: Ref, b: Ref) -> bool:
    """Equal DOI or arXiv id, else title similarity >= TITLE_MATCH_THRESHOLD.

    Identifiers confirm but never veto: a preprint and its venue version carry
    different DOIs but are the same paper.
    """
    if a.doi and a.doi == b.doi:
        return True
    if a.arxiv and a.arxiv == b.arxiv:
        return True
    return bool(a.title and b.title) and title_similarity(a.title, b.title) >= TITLE_MATCH_THRESHOLD
```

A1 also maps a `10.48550/arXiv.X` DOI onto `arxiv=X`. That lets an arXiv-DOI
ref match an `eprint` ref by id.

**Trade-off, to record in the docstring:** a hallucinated DOI with a
near-identical title now counts as a hit. That is acceptable, because P/R
measures *which papers* are cited. Bibliography validity is the job of
`literature/verify.py`.

**Tests:**

- Update `test_same_paper_resolution_order`: the
  `not same_paper(Ref("1","same",doi=a), Ref("2","same",doi=b))` assertion
  flips to a positive match. This is an intended change in behaviour.
- Add the preprint-vs-venue case: "Attention Is All You Need" with
  `10.48550/arxiv.1706.03762` against `10.5555/3295222.3295349` matches.
- Add a different-title, different-DOI case that does not match.
- `test_citation_prf_with_p0_split` must still give 0.75 / 0.75.

---

## Group B — refinement scoring (`stage_impls/_review.py`, `stage_impls/_refinement.py`)

### B1. Baseline scored with evidence, candidates without it (important) — `_review.py:193`

**Cause:** stage 18 reviews `draft + experiment_evidence`. Stage 19's loop
reviews the bare candidate, and so does its own baseline fallback when
`reviews.json` is missing.

**Fix:** a single rule for "the text the ensemble scores", applied in both
stages.

- `_refinement.run_refinement_loop` gains a keyword argument
  `review_context: str = ""`.
- Its inner `review(text)` and the baseline fallback both call
  `review_text(ensemble, text + review_context, source)`.
- Stage 19 passes `review_context=_collect_experiment_evidence(run_dir)`. That
  helper is already in `_review.py`, which stays the only place that knows
  about evidence.
- Stage 18 stays unchanged: it already scores `draft + experiment_evidence`.
- The revision LLM still receives the bare draft. Evidence is reviewer
  context, not paper text, so it must never enter `best_text`.

**Tests** (`tests/test_stage_refinement.py`):

- Monkeypatch `_collect_experiment_evidence` to return `"\n\nEVIDENCE"`.
- The stub `review_text` records the text it receives.
- Assert that every scored text ends with `"EVIDENCE"`, and that
  `paper_revised.md` does not contain it.

### B2. The ensemble path drops `_quality_suffix` (nit) — `_review.py:187`

**Decision: no code change, document it.** Appending stage 17's "flag these
issues" warnings to the *scored* text would bring back the B1 bug in a new
form. The warnings describe the original draft, so after a revision that
fixes them they would still pull the candidate's score down. Stage 19 already
gives the same issues to the reviser through `_quality_prefix`
(`revision_directives`).

**Change:** add a two-line comment at the ensemble branch saying why
`_quality_suffix` is left out on purpose. The finding is then reported as
`no_change_needed`, with that reason.

---

## Group C — citation guard (`berb/integrity/revision_guard.py`)

### C1. Multi-key brackets `[a2020x, b2021y]` are not extracted (important) — line 56

**Cause:** `_RE_BRACKET_CITE_KEYS` matches only a single key per bracket.
`_export.py:804-819` (BUG-187) already handles the multi-key form, inline.

**Fix:** replace the single-key regex with "bracket group, then split", using
the same rule as `_export.py`.

```python
_CITE_KEY: Final = r"[a-zA-Z]+\d{4}[a-zA-Z0-9_-]*"
_RE_CITE_KEY_FULL: Final = re.compile(_CITE_KEY)
_RE_BRACKET_GROUP: Final = re.compile(r"\[([^\]\n]{1,300})\]")
_RE_LIST_SEP: Final = re.compile(r"[,;]\s*")


def _bracket_cite_keys(text: str) -> set[str]:
    keys: set[str] = set()
    for m in _RE_BRACKET_GROUP.finditer(text):
        parts = [p.strip() for p in _RE_LIST_SEP.split(m.group(1)) if p.strip()]
        if parts and all(_RE_CITE_KEY_FULL.fullmatch(p) for p in parts):
            keys.update(parts)
    return keys
```

A group is accepted only when *every* part is key-shaped. That keeps
`[see Table 2]` and `[0.5, 0.7]` out. `known_keys` filtering stays as it is.
Leave `_export.py` alone for now: moving it onto this helper is a separate
refactor and is out of scope.

**Tests** (`tests/test_integrity_revision_guard.py`):

- A key dropped from `[he2016deep, vaswani2017attention]` is reported.
- The `;` separator works.
- `[see Table 2]` and `[1, 2]` give no keys.
- The existing single-key tests still pass.

---

## Group D — `berb eval sxs` (`berb/cli.py`)

### D1. One judge error aborts the batch (nit) — line 1122

**Fix:** in `cmd_eval`, catch errors per pair. The pure `sxs` and `llm_judge`
stay unchanged: turning a failure into a silent tie inside the judge would
skew the statistics.

```python
results, rows = [], []
for i, (a, b) in enumerate(pairs):
    try:
        r = pq.sxs(a or "", b or "", judge=judge)
    except Exception as exc:  # noqa: BLE001 - one bad call must not lose the batch
        print(f"Warning: pair {i} failed: {exc}", file=sys.stderr)
        rows.append({"index": i, "error": str(exc)})
        continue
    results.append(r)
    rows.append({"index": i, **r.to_dict()})
```

- The summary is computed over `results` only.
- The report gains `"errors": n`.
- The report is still printed and written.
- The command returns `1` if any pair failed, otherwise `0`.

**Test:** a monkeypatched `llm_judge` raises on the second call. Assert:

- exit code 1;
- the report has one pair and one error row;
- the `--output` file exists.

### D2. No bias warning when `--judge-model` is left out (nit) — line 1121

**Fix:** set `effective = args.judge_model or config.llm.primary_model`, warn
when that equals `config.llm.primary_model`, and keep passing
`model=args.judge_model` so routing does not change.

**Test:** a config fixture without `--judge-model` and a stub
`create_llm_client`. Assert that the warning appears on stderr.

---

## Group E — config validation (`berb/config.py`)

### E1. `loop_personas` is not validated (nit) — line 1909

**Fix, in two parts:**

1. In `_parse_writing_config`: when `isinstance(personas, str)`, set
   `personas = (personas,)`.
2. In `validate_config`: if `writing.refinement.loop_personas` is set,
   lazy-import `REVIEWER_PERSONAS` from `berb.review.ensemble` and add an
   error for each unknown id, for example
   `writing.refinement.loop_personas: unknown persona 'reviewer_6'`. The lazy
   import inside the function avoids a cycle between config and review at
   import time; `ensemble.py` imports only `berb.utils`. An empty list is
   also an error, because the ensemble rejects it.

**Tests:**

- A string value parses to a 1-tuple.
- An unknown id gives a `validate_config` error.
- Valid ids give no error.

---

## Group F — refinement chart (`berb/experiment/visualize.py`)

### F1. Rejected rounds are plotted as iterations (nit) — line 794

**Fix:** plot the kept-draft trajectory, meaning the baseline plus the rounds
whose `outcome` starts with `"accepted"`.

```python
scores = [log["baseline"]["overall"]] + [
    r["after"]["overall"]
    for r in log.get("rounds", [])
    if r.get("after") and str(r.get("outcome", "")).startswith("accepted")
]
path = plot_iteration_scores(
    scores,
    output_dir / "iteration_scores.png",
    threshold=None,
    title="Refinement score (kept draft)",
)
```

The `threshold=7.0` line has no meaning for refinement, which has no
threshold. `plot_iteration_scores` therefore takes `threshold: float | None =
7.0` and skips the `axhline` when it is `None`. This is a one-line guard in
the existing function, with no new function.

**Test:** a `revision_log.json` with one accepted round and one rejected
round. Monkeypatch `plot_iteration_scores` and assert that it receives
`[baseline, accepted]`.

---

## Group G — unused `images` parameter (`berb/pipeline/_prompt_helpers.py`)

### G1. `images=` has no production caller (nit) — line 154

PR1 added it as groundwork for PR5 (`writing.figures.pass_images_to_writer`),
which is not built. Under the reachability ratchet and the "Simplicity First"
rule, unused API surface should not wait on a future PR.

**Fix:**

- Remove the `images` parameter and its `vision` branch.
- Return the `messages` type to the narrowest one that still type-checks.
- Delete `tests/test_chat_with_prompt_images.py`.
- In `tasks/paper_orchestra_implementation_plan.md`, move "PR1 item 6" into
  PR7's scope (its first caller, `writing.figures.pass_images_to_writer`).

**Alternative, if PR5 is next:** keep the parameter and report the finding as
`skipped`. Recommendation: remove it.

---

## Housekeeping (same commit as G)

- `tasks/paper_orchestra_implementation_plan.md`: change "### Status
  (implemented, uncommitted)" to "(implemented, committed `0f9af7d`)".
- Add a "Review" section to the end of this file once the work is done.

## Order and verification

1. Commit order is A, C, B, D, E, F, G. A and C are pure and independent;
   B is the riskiest.
2. After each group, run the related tests, `ruff check` and `ruff format
   --check` on the touched files only, because the local ruff version
   differs from the pinned 0.15.22.
3. At the end, run the full CI gate set:
   - `pytest -m "not slow and not e2e and not llm"`;
   - `ruff check berb/ tests/`;
   - `mypy berb/ --python-version 3.11` (expect only the 4 pre-existing yaml
     stub errors);
   - `python scripts/check_reachability.py --allowlist .reachability-allowlist --max-unreachable-loc 686`.
4. Re-report all ten findings with their outcomes: B2 is `no_change_needed`,
   and the rest are `fixed`, or `skipped` if G is kept.

## Review (2026-12-01, implemented, uncommitted)

All ten findings are handled: nine fixed, and B2 is `no_change_needed` with a
comment in the code.

Deviations from the plan:

- A1: the `(?<![\d.])` lookbehind was dropped. It blocked the arXiv-DOI case
  (`arxiv.` + id), and every pattern already has its own left anchor.
- E1: `REVIEWER_PERSONAS` has six personas (`reviewer_1`..`reviewer_6`), not
  five.
- G1: the parameter's first caller is PR7, not PR5. The plan doc now says PR7.
- No per-group commits were made: nothing is committed until the user asks.

Verification:

- New and updated tests pass:
  - `test_paper_quality.py` 14;
  - `test_integrity_revision_guard.py` 39;
  - `test_stage_refinement.py` 10.
- Fast suite: 4795 passed, 2 failed, 4 errors.
  - The 2 failures are the same as before this round:
    - `test_symlink_escape_rejected`, a Windows symlink privilege problem;
    - `test_exporter_missing_vault_path`.
  - The 4 `test_berb_pdf_ingestor.py` errors are PermissionErrors under
    xdist. That file passes 16/16 when run on its own.
- ruff check is clean on the touched files.
- ruff format is clean after reformatting two test files; both changes were
  line-length only.
- mypy shows only the 4 pre-existing yaml-stub errors.
- Reachability passes at 686.

## Not in scope

- Moving `_export.py`'s inline multi-key parser onto `_bracket_cite_keys`.
- Old-style arXiv ids.
- Exercising the refinement loop and the SxS judge against a real LLM.
  Neither has been tried yet, and that remains true after these fixes.
