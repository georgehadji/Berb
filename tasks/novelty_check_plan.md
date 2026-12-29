# Novelty check plan

Written 2026-12-29. Status: approved, nothing built. Work starts after
[georgehadji/Berb#35](https://github.com/georgehadji/Berb/pull/35) is merged.

## Goal

For each hypothesis, answer one question with evidence: has someone already
done this? Then use the answer to revise the hypothesis, choose baselines and
write the related work.

## Why the current check does not work

Measured on the saved pilot runs, without any model call.

| Problem | Evidence |
|---|---|
| The score cannot fire | All 5 runs scored 1.0 with 0 similar papers. The highest similarity in any run is about 0.10; the threshold is 0.25. |
| Whole hypotheses are compared with abstracts | A hypothesis has 73 to 637 words. The paper Perplexity named as the closest overlap ranks 320 to 325 of 467 to 639 candidates. |
| The search queries are poor | Examples: `hypothesis strongest solution comprehensive multi-phase`, and the first 200 characters of a paragraph. |
| New papers are ignored | Only the 30 most cited search results are scored (`berb/literature/novelty.py:333`). |
| Nothing reads the result | `novelty_report.json` has no reader, so `differentiate` changes nothing. |

A one-sentence claim already ranks far better. With hand-written claims and
today's keyword score, the same paper moves from rank 325 to 33 (run A) and
from 320 to 21 (run A2).

## Design

```
hypotheses.md
   | split                                   pure
   v
claims: one sentence, 2-4 core criteria,     1 model call for all hypotheses
        2 short queries each
   | search + candidates.jsonl               existing search
   v
pool of papers
   | rank per claim, keep 40                 existing reranker, keyword fallback
   v
criteria each paper meets, with quotes       1 model call per hypothesis
   | check quotes, derive the verdict        pure
   v
novelty_report.json, closest_work.md
```

**The model extracts, the code decides.** The model only says which criteria a
paper meets and copies a sentence from its abstract as proof. Code checks that
the sentence is really there and derives the verdict:

| Verdict | Rule |
|---|---|
| `full` | One paper meets every core criterion, each with a verified quote |
| `partial` | A paper meets some core criteria with verified quotes, or Perplexity names an overlap |
| `none` | Papers were judged and none meets a core criterion |
| `unknown` | No papers, or the model call failed. Never shown as novel. |

The numeric `novelty_score` goes away. Its only reader is a log line.

## Modules, paradigms and patterns

| Module | Paradigm | Pattern | Why it fits |
|---|---|---|---|
| `berb/literature/novelty.py` | Functional core: frozen dataclasses and pure functions | Pipes and filters behind one facade, `check_novelty` | Every step maps data to data, so most tests need no mocks |
| Verdict in `novelty.py` | Declarative | `StrEnum` plus one rule function | Same style as `VerifyStatus` and `ClaimVerdict`; no invalid states |
| Model, search and ranking calls | Dependency injection with plain callables | Strategy (reranker or keyword order) | Tests pass functions. `literature/` never imports `pipeline/`. |
| `stage_impls/_synthesis.py` | Imperative shell | Thin adapter around the facade | Stage code keeps the file access, model choice and error handling |
| Revision step | Bounded loop, one round | Evaluator-optimizer, as in the falsification critic | Reuses `_repair_hypothesis` |
| Quote check | Pure predicate | Guard clause | Reuses the text normalizer in `berb/integrity/anchors.py` |
| `_prompt_helpers.py` | Procedural | Existing opt-in flags of `_build_context_preamble` | One place feeds stages 9, 16 and 17 |

Deliberately left out: a class hierarchy of checkers, a `Protocol` with one
implementation, a new config section, an async rewrite and a plugin registry.
None has a second user.

### Types

```python
class Overlap(StrEnum):
    FULL = "full"
    PARTIAL = "partial"
    NONE = "none"
    UNKNOWN = "unknown"

@dataclass(frozen=True)
class Claim:
    text: str
    criteria: tuple[str, ...]
    queries: tuple[str, ...]

@dataclass(frozen=True)
class Match:
    paper: Paper
    quotes: dict[int, str]      # criterion index -> verified quote
    note: str = ""              # Perplexity's reason; it has no quote

@dataclass(frozen=True)
class NoveltyVerdict:
    claim: Claim
    overlap: Overlap
    matches: tuple[Match, ...]  # closest first

def check_novelty(
    topic: str,
    hypotheses: Sequence[str],
    seen: Sequence[Paper],
    *,
    ask: Callable[[str], str],
    search: Callable[[list[str]], list[Paper]],
    rank: Callable[[str, list[Paper]], list[Paper]],
    web_check: Callable[[Sequence[Claim]], list[Match]] | None = None,
) -> tuple[NoveltyVerdict, ...]: ...
```

The signature can change freely: `check_novelty` has one caller and is not in
`berb.literature.__all__`.

### Decisions already made

- **40 papers per hypothesis, not the 15 I first suggested.** Keyword ranking
  put the known overlap at 21 and 33, so 15 would miss it whenever the reranker
  is unavailable. The rank under the reranker is not measured.
- **The judge is the `review` model** when `models.by_stage` is on, chosen as
  `_execution.py:575` chooses the vision model. The stage 8 model should not
  grade its own hypotheses. Passing `model=` skips the fallback chain, so a
  failed call is retried once on the stage model, then gives `unknown`.
- **The novelty step runs before the falsification critic**, so the critic
  examines the text that stage 9 will use.
- **It never stops the run.** A failure gives `unknown` and a warning. A
  hypothesis that is still fully covered after revision continues, and the paper
  must present it as a replication or extension.
- **Perplexity stays a second opinion.** It gets the short claims and must say
  which claim each paper overlaps. It can raise `none` to `partial`, never to
  `full`, because its reasons carry no checkable quote.
- **Abstracts and titles are untrusted.** They go through `wrap_untrusted` in
  every prompt.

## PR 1: a check that measures correctly

It changes the report only, so a wrong verdict cannot damage a run yet.

- [x] Branch `feat/novelty-check` from the updated `main`.
- [x] `_synthesis.py`: extract `_split_hypotheses`. It must accept
      `## Hypothesis 1`, `## H1: title` and a title on the next line, and drop
      the "Perspective Scores" section. The critic uses it too. Today the
      critic splits only on `## Hypothesis`, so it treats `## H1` and `## H2`
      as one text.
- [x] `novelty.py`: add the types, the claim and judge prompts, reply parsing,
      the quote check, the verdict rule and `check_novelty`.
- [x] `novelty.py`: remove `_assess_novelty`, `_title_similarity`, the threshold
      and `_build_novelty_queries`. Keep the keyword similarity as the fallback
      ranking.
- [x] Move `_rerank_candidates` from `_literature.py` to `_helpers.py` with a
      `top` argument, so stages 5 and 8 share it.
- [x] `anchors.py`: make the text normalizer public instead of copying it.
- [x] `_synthesis.py`: wire it in. Search with at most 6 queries in total (now 5).
- [x] Write `novelty_report.json` with the verdict, criteria, quotes and full
      paper records per hypothesis, and `closest_work.md` for people to read.
- [x] Without a model (`llm is None`), skip the check and write `unknown`.
- [x] Credit EvoSkills (Apache-2.0) in the module docstring for the short-query
      and core-criteria rules. No text or code is copied.

### Tests, in `tests/test_berb_novelty.py`

- [x] A paper that meets every criterion with real quotes gives `full`.
- [x] A quote that is not in the abstract does not count.
- [x] Criteria met by two different papers give `partial`, not `full`.
- [x] No papers, a failed call and an unreadable reply each give `unknown`.
- [x] A paper with no citations is judged when it ranks in the top 40.
- [x] Perplexity alone never gives `full`.
- [x] An abstract containing instructions stays inside the untrusted block.
- [x] A failed reranker falls back to keyword order.
- [x] The three heading formats split correctly, for the critic as well.
- [x] Replace the old score tests. Check the other tests that run stage 8 with
      scripted replies (`test_synthesis_regression.py`, `test_e2e_*.py`,
      `test_berb_executor.py`, `test_honest_status.py`), because the number and
      order of model calls change.

### What differs from the plan

- The shared reranker fallback is `try_rerank` in `berb/llm/rerank.py`, not a
  helper in `_helpers.py`. Stages 5 and 8 rank different types, so only the
  model call and its fallback are common.
- The novelty step still runs after the critic. In this PR it only reports, so
  it should describe the final text. PR 2 moves it before the critic, together
  with the revision that needs that order.
- The keyword fallback counts the share of the claim's words that a paper
  contains. The old measure divided by the length of the paper's text, so up to
  25 of the top 40 had no abstract. The known overlap now ranks 8 and 28, not
  21 and 33 (same hand-written claims).
- `none` also needs a search that found papers for the claim, and a claim with
  fewer than two criteria is not judged. Both give `unknown`.

## Calibration, before PR 2

A verdict should not rewrite hypotheses until its error rate is known.

- [x] Build about 12 labelled claims: 4 restate a paper in the saved candidates
      (expected `full`), 4 change one criterion (expected `partial`), and 4
      combine unrelated criteria (expected `none`).
- [x] Run the judge on them twice with the saved candidates as the pool.
- [x] Rerun the saved hypotheses of runs A, A2 and C and read every verdict.
- [ ] Go on to PR 2 only if no `none` or `partial` claim is judged `full`, and
      at least 3 of the 4 restatements are.

This is a paid run. At list prices I estimate $2 to $4, mostly judge calls. It
needs your approval first.

### Results, 2026-12-29

**No new claim was judged `full`, but the last test is incomplete.** Low credit
stopped 2 of its 12 claims, and a fallback model judged most of the others.

**Labelled claims: 36 of 36 correct.** Each of the 12 claims was judged three
times. No `none` or `partial` claim was judged `full`, and all 4 restatements
were. Two passes ran without the reasoning effort that stage 8 sets; the third
ran with it, and there OpenAI's fallback model answered some calls because the
account's credit was low. I wrote the criteria by hand, one condition each, so
this tests the judge and not the step that writes the criteria.

**Saved hypotheses before the fix, with stage 8's settings and without
Perplexity:**

| Run | Hypothesis 1 | Hypothesis 2 |
|---|---|---|
| A | `partial` | `partial` |
| A2 | `none` (`partial` in an earlier pass) | `none` |
| C | `none`, wrong | `none`, wrong |

"How Much Does Label Smoothing Help?" is among run C's candidates, at keyword
rank 11 and 5. Its abstract reports that smoothing worsens models that are
already well calibrated and helps the others, fits a threshold between the two
and tests it on held-out cells. It also reports that temperature scaling matches
or beats smoothing. Those are the main findings of hypotheses 1 and 2.

The reranker put that paper in the top 14, so the judge read it. It met no
criterion because the claim prompt wrote bad ones:

1. Each joined several conditions, which no single sentence of an abstract
   proves. Splitting them was not enough: run C stayed `none`.
2. The finding named the hypothesis's own metric, "posterior error", while the
   paper reports calibration error.

The prompt now asks for one condition per criterion and a finding worded without
the setting or the metric. Both hypotheses of run C are then `partial` and cite
the paper, with verified quotes for 3 of 4 and 1 of 3 criteria. This used the
saved candidates, without a new search.

**Labelled claims after the fix, with criteria written by the model:**

| Expected | Verdicts |
|---|---|
| 4 `full` | 4 `full` |
| 4 `partial` | 4 `partial` |
| 4 `none` | 1 `none`, 1 `partial` (wrong), 2 not judged |

OpenRouter refused calls for low credit. The two claims not judged are the one on
the time of day and the one on spiking networks. OpenAI's fallback model judged 9
of the other 10, and the usual review model judged 1, so this says little about
the usual judge.

**Known weakness:** some criteria are too general. The wrong `partial` comes from
"applies label smoothing during training", which many papers meet. Treat
`partial` as "read these papers", not as proof of overlap.

**Not repeated after the fix:** runs A and A2.

- [x] Ask for one condition per criterion, with the finding worded on its own.
- [ ] Judge all 12 labelled claims with criteria written by the model. Go on to
      PR 2 only if no `none` or `partial` claim is `full`. (10 of 12 judged,
      none of them wrongly `full`.)

Semantic Scholar and OpenAlex refused most searches during these runs, so the
new papers came mainly from arXiv.

## PR 2: use the result

- [x] **Stage 8, revise once.** For `full`, rewrite the hypothesis with the
      overlapping paper and the criteria it covers, then check it again with new
      queries. `_repair_hypothesis` and the new `_differentiate_hypothesis` share
      one helper, `_revise_hypothesis`, which takes the reason. The rewrite is
      kept only if the second check gives `partial` or `none`.
- [x] The novelty step runs before the critic, so the critic judges the text
      that stage 9 reads.
- [x] **Stage 9, baselines.** Add `include_closest_work` to
      `_build_context_preamble`, wrapped as untrusted. Ask for the closest
      method as a baseline where it can be run.
- [x] **Stages 16 and 17, framing.** Use the same flag. The paper must compare
      itself with the closest work and must not claim to be first when the
      verdict is `full`, `partial` or `unknown`.
- [x] **Bibliography.** The writer can cite only papers in `references.bib`, and
      search results from stage 8 are not there. Merge them at stage 16 with
      `merge_candidates` and `merge_bibtex`, skipping papers already listed.
      This must also work when `writing.targeted_citations` is off, which is the
      default. Do not write merged copies in `stage-08`: they would hide a rerun
      of stage 4. Only papers with a verified quote are merged, at most 5 per
      hypothesis: a result of the web search may not exist.
- [x] Tests: one revision at most; a revised text reaches `hypotheses.md` and
      the critic; a failed revision keeps the original; stages 9, 16 and 17
      receive the closest work; its citation key survives to the export; a rerun
      of stage 4 is not hidden.
- [ ] One full pipeline run, with your approval, to confirm that a closest paper
      appears as a baseline or in Related Work.

## Documentation, with each PR

- [x] `docs/map/objects/literature/novelty.md` and the "act on the novelty
      result" row in `docs/map/effects/CONTEXT.md`. Both say that nothing reads
      the report.
- [x] The `berb/literature/` row in `CLAUDE.md`, if the wording needs it. It does not.

## Checks for each PR

`ruff check`, `ruff format --check` with the pinned version, `mypy`, the
reachability gate with CI's exact flags, and the full test suite compared with
the baseline: 2 failures and 4 errors that occur only on this machine.

## Cost and time per run

With 3 hypotheses: 1 claim call, 3 judge calls of about 14,000 input tokens
each, 3 rerank calls, and the existing Perplexity call. At list prices the
additions cost roughly $0.20 to $0.50. A revision adds up to 3 calls per fully
covered hypothesis. The discovery loop repeats stage 8, so it multiplies this.
These are estimates; calibration will measure them. Search time is also unknown.

## Known limits

- **Overlap that appears only in the full text is missed.** The abstract of
  "Instance-based Label Smoothing..." does not mention the synthetic experiment
  that Perplexity cites, so the judge can reach `partial` at best. In run C that
  paper was not among the candidates at all. If calibration shows this matters,
  the next step is to read the text of the 3 closest papers.
- **Papers without an abstract** (9 to 11% of the saved candidates) can be
  matched only by title, so they cannot give a quote. They are listed, not judged.
- **All pilot runs share one topic**, label smoothing. Calibration on it says
  little about other fields.

## Decisions, approved 2026-12-29

1. A hypothesis still fully covered after one revision: the run continues and the
   paper presents it as a replication or extension.
2. Two PRs, with calibration between them.
3. Open: the calibration budget (estimate $2 to $4). Ask before the paid run.
