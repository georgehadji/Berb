# PaperOrchestra PR6 — targeted citation resolution

Spec: `tasks/paper_orchestra_implementation_plan.md` §PR6. This file is the
as-explored plan and records where it departs from the spec.

## Goal

PR5's structured outline names works the paper should cite
(`SectionPlan.citation_hints`: datasets, baselines, metrics, methods). Today
they are rendered as "cite if listed in AVAILABLE REFERENCES, otherwise
mention without a citation", so a hint for a work stage 4 never retrieved
(e.g. the canonical dataset paper) can only be mentioned, never cited.

PR6 resolves each hint to a real paper through the literature APIs, adds the
hits to the run's bibliography at stage 16, and tells the stage-17 writer the
cite key. Ships off (`writing.targeted_citations.enabled: false`).

## Current state (explored)

- `search_papers(query, *, limit, sources, ...)` (`literature/search.py:157`)
  sleeps 0.5 s after OpenAlex and 1.0 s after Semantic Scholar, with a cache
  fallback. It is not sleep-free as the spec assumed.
- `title_similarity(a, b)` (`literature/verify.py:160`) gives word overlap over
  the longer title.
- `Paper` (`literature/models.py:33`) is frozen. It provides `cite_key`
  (`last+year+keyword`), `to_bibtex()` and `to_dict()`, which is the
  `candidates.jsonl` row shape including `cite_key`.
- `_read_prior_artifact` returns the newest `stage-NN` match, so a stage-16
  copy of `candidates.jsonl` or `references.bib` shadows stage 4's copy for
  every later reader.
- `_chat_with_prompt` takes no `temperature`. `LLMClient.chat` does.

### Shadowing audit (mandatory)

**Readers of `references.bib` after stage 16**

| Reader | Stage | Effect of the stage-16 merged copy |
|---|---|---|
| `_paper_writing.py:2382` pre-verify + AVAILABLE REFERENCES | 17 | Wanted. New entries go through the same P3 hallucination pre-verify. Only keys that survive reach the prompt. |
| `_refinement.py:104` | 19 | Wanted. The revision guard knows the new keys. |
| `_export.py:690`, `:1348` | 22 | Wanted. Stage 22 then writes its own `stage-22/references.bib`. |
| `_citations.py:440` | 23 | Reads stage 22's copy, which descends from the merge, and re-verifies every entry. This is the spec's final check. |
| `report.py:139` | report | Hard-codes `stage-22`, then falls back to `stage-04`. The fallback misses targeted entries only when stage 22 never ran. It is a count line, so it is left as is. |

**Readers of `candidates.jsonl` after stage 16**

| Reader | Stage | Effect |
|---|---|---|
| `_paper_writing.py:561` (style mining), `:599` (style fingerprint) | 17 | Abstracts of targeted papers join the sample. Harmless. |
| `_paper_writing.py:2416` (AVAILABLE REFERENCES list) | 17 | Wanted. This is how the writer sees the new keys. Rows are filtered by `verified_keys`. |
| `_export.py:1450` | 22 | Wanted. |

Readers before stage 16 (stages 5 and 9) are unaffected. A rollback re-runs
stage 16 before stage 17, so a stale merge cannot reach the writer.

## Design

### `berb/literature/targeted.py` (new, pure, injected I/O)

```python
@dataclass(frozen=True)
class ResolvedHint:
    hint: CitationHint
    paper: Paper | None
    title: str | None          # canonical title the LLM proposed
    similarity: float
    outcome: Literal["resolved", "no_title", "no_match", "low_similarity",
                     "year_mismatch", "duplicate", "search_error"]

def resolve_hints(
    hints: Sequence[CitationHint],
    *,
    propose_titles: Callable[[Sequence[CitationHint]], Sequence[str | None]],
    search: Callable[[str], Sequence[Paper]],
    existing_titles: Collection[str] = (),
    existing_keys: Collection[str] = (),
    max_hints: int = 20,
    min_similarity: float = 0.80,
) -> tuple[ResolvedHint, ...]

def merge_candidates(existing_jsonl: str, papers: Sequence[Paper]) -> str
def merge_bibtex(existing_bib: str, papers: Sequence[Paper]) -> str
```

`resolve_hints` works in five steps:

1. Dedupe hints by normalised `name`, then cap at `max_hints`.
2. Make one `propose_titles` call for the batch. A length mismatch or an
   exception turns every hint into `no_title`. Never raises.
3. For each title, call `search(title)`. Each call is wrapped, so an exception
   gives `search_error` and the loop goes on.
4. Pick the best hit by `title_similarity`.
   - Below `min_similarity`: `low_similarity`.
   - `|year - year_hint| > 1` when both are known: `year_mismatch`.
   - Metadata comes only from the API `Paper`; the LLM supplies only the query.
5. A hit whose normalised title is already in `existing_titles`, or whose
   `cite_key` is in `existing_keys` or already resolved in this batch, becomes
   `duplicate`. The writer can still cite the existing entry.

The merge helpers return the input unchanged, byte for byte, when `papers` is
empty. Otherwise they append. Rows are `p.to_dict() | {"source": "targeted"}`.

### `CitationHint.cite_key` (PR5 model, additive)

Add `cite_key: str | None = None` to `CitationHint`. Stage 16 fills it on
resolved hints before rendering. `_render_section` then says "Cite
[key] if it is listed in AVAILABLE REFERENCES ({kind}): name…", and keeps the
old wording when the key is unset. The rule stays conditional because stage
17's pre-verify can still drop the entry.

### Stage 16 shell (`_execute_paper_outline`)

Runs only when `targeted_citations.enabled` is on, a structured plan exists
and the plan has hints. Hints exist only in the JSON plan; when
`writing.outline.structured` is off, log once and skip.

1. `propose_titles`: one `llm.chat` call with a new prompt
   `targeted_citation_titles` (json_mode, `temperature=0.0`). Input is the
   hints as JSON, fenced with `wrap_untrusted`. Output is
   `{"titles": [str|null, ...]}`.
2. `search`: `search_papers(title, limit=3, sources=("openalex",
   "semantic_scholar"), s2_api_key=config.llm.s2_api_key)`.
3. `existing_*` come from stage 4's `candidates.jsonl` and `references.bib`.
4. Write `candidates.jsonl` and `references.bib` (the merged full sets) plus
   `targeted_citations.json` (every `ResolvedHint`, including misses) into
   `stage-16/`, only when at least one hint resolved. Stale copies of all
   three are always unlinked first, matching the PR5 `outline.json` pattern.
5. Re-render `outline.md` and `outline.json` from the plan with the filled
   keys.
6. Fail open: any exception keeps the PR5 outline and writes no merge.

### PR4 coverage hook

`_coverage_directives` adds the `cite_key`s in `targeted_citations.json` to
the shortlist keys. A hint the draft then fails to cite becomes a stage-19
revision directive. This is one extra `_read_prior_artifact` read.

### Config

`TargetedCitationConfig(enabled: bool = False, max_hints: int = 20)` under
`WritingConfig.targeted_citations`, parsed in `_parse_writing_config`. It is
documented in `configs/config.arc.example.yaml`, noting that it requires
`writing.outline.structured`.

## Deviations from the spec

1. **`search_papers` does sleep.** It waits about 1.5 s per hint with two
   sources. The `arxiv` source is dropped, since OpenAlex covers arXiv. The
   worst case at the default cap is about 30 s plus network time, for a
   feature that is off by default. The multi-query variant is not used.
2. **`ResolvedHint.outcome` replaces `status: VerifyStatus`.** Verification
   still happens downstream: the stage-17 P3 pre-verify and stage 23. A
   `VERIFIED` label at stage 16 would claim a check that has not run. The
   outcome records why a hint missed, which the eval needs.
3. **`CitationHint.cite_key` is added.** The spec stops at merging the
   bibliography. Without the key the outline still says "mention it without
   a citation" whenever the writer misses the match by eye.

## Tests

`tests/test_targeted.py` (pure, fakes):

- Resolves an exact title. A year off by 1 is accepted.
- Below 0.80 gives `low_similarity`. A year off by 2 gives `year_mismatch`.
- A `None` title gives `no_title`. A `propose_titles` exception or length
  mismatch makes every hint `no_title`.
- A `search` exception gives `search_error`, and the next hint still resolves.
- Duplicate hint names collapse. An existing title, an existing key or a
  same-batch key gives `duplicate`.
- `max_hints` caps the number of `search` calls.
- `merge_candidates` and `merge_bibtex` are byte-stable with no papers. Rows
  carry `source="targeted"`.

Plus:

- `tests/test_paper_plan.py`: render tests for a hint with and without a key.
- A stage-16 test with the flag on (fake LLM and fake search) checks that
  the three files are written and that `outline.md` carries the key.
- With the flag off, nothing is written.
- On a re-run with no hits, the stale merge is removed.

## Gates

`ruff check` / `ruff format` (touched files), mypy (baseline 4 yaml-stub
errors), reachability at 686 (`targeted.py` is imported by stage 16, so it
adds no dead LOC) and unit pytest (baseline 4829 passed).

## Not in scope

- Real-LLM / real-API run and `berb eval` side-by-side. These remain on the
  todo list with PR1–PR5.
- Resolving hints when the structured outline is off.

## Review

Implemented 2026-12-01, uncommitted.

**As built:**

- `berb/literature/targeted.py`: `resolve_hints`, `merge_candidates`,
  `merge_bibtex`.
- Stage 16 helpers in `_paper_writing.py`: `_pre_outline_text`,
  `_resolve_citation_hints`, `_with_cite_keys`, `_write_targeted`.
- `_targeted_keys` feeds the PR4 coverage shortlist, and those keys rank
  first.
- The prompt `targeted_citation_titles`.
- `TargetedCitationConfig`.

**Changes against the plan above:**

- **Outcomes.** `duplicate` now carries the existing entry's key, so the
  outline can say "Cite [existing]". A new `key_conflict` outcome covers a
  different paper that `Paper.cite_key` would give a key already taken,
  since appending it would corrupt the bib.
- **Merge source.** `_read_prior_artifact` is not used for the merge base.
  On a `--from-stage PAPER_OUTLINE` re-run after a full run, it returns
  stage 22's `references.bib` or stage 16's own earlier merge.
  `_pre_outline_text` reads the newest copy from a stage below 16, and the
  test pins this.
- **No `wrap_untrusted`.** Hints are not fenced, because they come from the
  run's own outline call, not from third-party text.
- **Test placement.** Keyed rendering is tested through the stage-16 test,
  not a separate `test_paper_plan.py` case.
- **Write rule.** `targeted_citations.json` is written whenever any hint was
  attempted, misses included, which the eval needs. The two bibliography
  files are written only when one resolves.

**Verification:**

- `tests/test_targeted.py`: 10 tests.
- `ruff check` and `ruff format` are clean on the touched files.
- mypy reports 4 errors, all the baseline yaml-stub ones.
- The reachability check passes at 686.
- `pytest -m "not slow and not e2e and not llm" -n auto`: 4839 passed. The
  failures are only the known environment ones: 3 failed, plus 4 xdist
  PermissionErrors.
- Not run against a real LLM or the real APIs.

## Review fixes (/code-review, 9 findings)

**Correctness:**

1. `validate_plan` clears any `cite_key` the outline LLM wrote, and
   `_with_cite_keys` always overwrites each hint's key, so only a real
   lookup can put a key in the outline.
2. A stage-4 re-run calls `_io_helpers._drop_targeted_merge`, which removes
   stage 16's merged `candidates.jsonl`, `references.bib` and
   `targeted_citations.json`. Otherwise those copies would shadow the fresh
   stage-4 set for stages 5–15 on a `--from-stage` re-run of an existing run.
   The file list is shared as `TARGETED_MERGE_FILES`.
3. `propose_titles` now:
   - parses with `parse_llm_json`, which tolerates code fences;
   - passes `strip_thinking=True`;
   - retries an empty reply once with twice the tokens, as
     `_structured_outline` does.

**Coverage directive:**

4. The targeted keys no longer go into the PR4 shortlist ratio.
   `_targeted_directives` adds a separate stage-19 directive naming the
   planned keys the draft left out. It runs when
   `targeted_citations.enabled` is on, independent of
   `related_work.coverage`.

**Robustness and logging:**

5. The merge write is guarded. On failure, every partial file is removed
   and stage 16 still succeeds.
6. The log line says "already in the bibliography", not "already cited".
7. Hints past `max_hints` are returned with a `capped` outcome, so they are
   logged.

**Documented limit:**

8. Similarity proves that the proposed paper exists, not that it is the
   right paper for the hint. The `resolve_hints` docstring now records
   this. `targeted_citations.json` keeps the proposed title so an eval can
   audit it. No code check was added: a name-in-title test would reject
   true positives such as CIFAR-10 and its tech-report title.

**Conventions:**

9. Tests renamed to `tests/test_targeted.py`, following the CLAUDE.md rule
   that test files mirror module names.

**Verification:**

- 3 new tests.
- ruff, mypy and the reachability check are clean.
- Unit tests: 4842 passed. The only failures are the known environment ones.

## Review fix (third /code-review, 1 nit)

Supersedes item 5. Lookup and merge write are now separate guarded steps,
each with its own warning:

- A failed lookup leaves no targeted files and an outline without keys.
- A failed merge write calls `_unmerged_targeted`. It removes the partial
  `candidates.jsonl`/`references.bib` but keeps `targeted_citations.json`
  for audit. Newly resolved hits keep their row but lose their `cite_key`,
  so neither the outline nor the stage-19 directive names them. Duplicate
  keys were already in the bibliography and stay in the outline.

Tests: the failed-write test now asserts the log survives, and a new test
covers a failed lookup. Unit tests: 4844 passed, same known environment
failures.
