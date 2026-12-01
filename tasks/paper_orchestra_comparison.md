# PaperOrchestra vs Berb — comparison and proposals

Date: 2026-11-24. Source: google-research/paper-orchestra (code read via `gh api`),
arXiv:2604.05018 (read to ~60%; appendix not read). Berb claims verified by
file:line reads; nothing executed.

Implementation plan: `tasks/paper_orchestra_implementation_plan.md`.

## What PaperOrchestra is

A writing-only multi-agent system (Gemini-3.1-Pro). Input: idea markdown +
`experimental_log.md` (+ optional figures) + a LaTeX template with
`guidelines.md`. Output: compiled PDF. It does **not** run experiments.
~60-70 LLM calls, ~40 min per paper (self-reported).

Pipeline:
1. **OutlineAgent** — one structured JSON: `plotting_plan`,
   `intro_related_work_plan` (intro search directions; 2-4 related-work
   clusters each with SOTA mission, limitation hypothesis, search queries,
   bridge-to-our-method), `section_plan` with `content_bullets` and
   `citation_hints` for every dataset/baseline/metric/optimizer.
2. **Literature agent ‖ Plotting agent** (parallel).
   - Literature: exploration tasks (10-15 candidates, T=0.4) + targeted tasks
     from `citation_hints` (exactly 1 candidate, T=0.1) via Flash + Google
     Search; each verified on Semantic Scholar (fuzzy title >70, +10 year bonus),
     metadata taken from S2 only, papers without abstract dropped. Writes
     Intro + Related Work from a **closed list with abstracts** and a
     **cite ≥90% of collected papers** quota.
   - Plotting (PaperBanana): few-shot retrieval → planner → stylist →
     matplotlib code or image model → **VLM critic up to 3 rounds** → caption.
3. **SectionWritingAgent** — one multimodal call; sees figure rasters; exact
   numbers from the log; booktabs tables.
4. **ContentRefinementAgent** — compile → AgentReview-style 3-review ensemble +
   AC merge → "rebuttal via revision" → recompile → re-review, ≤3 rounds.
   **Accept/revert rule:** overall ↑ accept; ↓ revert and stop; equal → reject
   if sub-axis losses exceed gains. Then one **VLM layout pass** on page-grid
   images (layout-only fix, kept only if it compiles).

Reported effect (LLM-judged, self-reported): refinement wins 79-81% vs
unrefined, +19/+22 simulated-acceptance points; ~46-48 citations vs 9-14 for
baselines; human SxS literature-review margin 50-68%.

Evaluation kit (`autoraters/`): citation F1 vs ground truth with P0
(baselines/datasets/metrics) vs P1 (background) recall; skeptical 6-axis
literature-review rubric with anti-inflation caps; pairwise SxS judges run
twice with order swapped.

## Where Berb is already stronger — do not regress

| Area | Berb | PaperOrchestra |
|---|---|---|
| Experiments | Runs them (stages 9-15) | Assumes a log exists |
| Number grounding | VerifiedRegistry, pre-built results tables, condition whitelist, unverified numbers sanitized at stage 22 | Prompt rule "do not hallucinate numbers" |
| Citation enforcement | Invented cite keys and hallucinated bib entries **block export** (`_export.py:959-1019`) | Prompt-only; no check that `\cite{}` keys exist |
| Verification sources | CrossRef/DataCite DOI, OpenAlex, arXiv, title search; retraction + paper-mill screening | Semantic Scholar only |
| Title match | word-set overlap ≥0.80 VERIFIED (`verify.py:159-172`) | fuzz.ratio >70 — laxer |
| Review | 6 weighted personas incl. proof checker, conflict detection (`review/ensemble.py`) | 3 generic "benign" reviewers |
| Templates | 7 venues (`templates/conference.py`) | CVPR 2025, ICLR 2025 |
| Integrity | claim manifest, anchors, revision guard, causal-overclaim, uncited screens | none |

Do **not** copy: PO's refiner rule "Never explicitly state a limitation"
(conflicts with Berb integrity), its S2-only metadata, its laxer title
threshold, or its "benign" reviewer persona (inflates scores).

## Gaps in Berb (verified)

1. **No score-gated refinement.** Stage 18 is one unscored markdown review;
   stage 19 is one revision that always wins (only a length guard,
   `_review.py:341-395`). `execute_iterative_pipeline`
   (`pipeline/iterative.py:310`) has no caller anywhere in `berb/` and has no
   best-of tracking. `research.quality_threshold` defaults to 0.0, but stage 20
   reads it as `quality_threshold or 5.0` (`_review.py:658`), so the effective
   threshold is 5.0; `graceful_degradation=True` (`config.py:187`) turns a
   failure into `decision="degraded"` rather than a stop.
2. **Related Work written blind.** Draft call 1 gets title / first author /
   venue / year / cite count per reference — no abstracts, no stage-6 knowledge
   cards (`_paper_writing.py:2195-2218`). Citation count 25-40 is prompt-only;
   the post-check only warns (`:901-927`). No coverage check against the shortlist.
3. **No structured outline.** `outline.md` is free markdown pasted into drafting;
   it drives neither figures, citations nor sections. FigureAgent runs at stage
   14, before the outline exists.
4. **No VLM figure critique in the paper path.** FigureAgent's critic reads the
   matplotlib *source* and pixel defects only. `VLMPlotCritic` is used only by
   stage-12 search (`_execution.py:490`), off unless
   `experiment.figure_agent.vision_model` is set (default "").
   The writer never sees figure images.
5. **No targeted citation search.** Stage 4 searches topic queries; nothing
   asks "which paper introduced dataset X / baseline Y". PO's P0-recall gains
   come from exactly this.
6. **Page limit hard-coded** `_page_limit = 10` (`_export.py:1497`), warn-only,
   not per venue; no layout review of the compiled PDF.
7. **LaTeX repair is regex-only** (`compiler.py:217`); on failure a
   `% WARNING` comment is prepended and the stage continues. (PO has no
   repair either — a chance to beat it.)
8. **No paper-quality eval harness.** `berb/assessor/` is parked; no SxS, no
   citation-F1, no judge/human agreement check. Without it, none of the items
   below can be shown to help.

## Proposals (ranked)

### P0 — fix

**1. Score-gated revision loop (stages 18-19).** Highest measured payoff in PO.
- Stage 18 emits structured JSON reviews (reuse `review/ensemble.py` personas
  and dimension schema; 3 personas per round to cap cost, full ensemble stays
  at stage 20).
- Stage 19 loops ≤N rounds (config, default 2): revise → re-review → apply PO's
  rule (overall ↑ accept; ↓ revert + stop; equal → reject if sub-axis losses >
  gains). Keep the best version, not the last.
- Revision guard and claim-manifest checks become accept conditions: a revision
  that drops conserved tokens or raises claim strength is rejected regardless
  of score.
- Delete `execute_iterative_pipeline` (or wire it, not both); it is dead and
  duplicates this.
- Cost: ≈ rounds × (1 revision + 3 reviews). Watch reviewer self-preference:
  use a different model for reviewer and reviser when available.

**2. Ground Related Work in abstracts and cards.**
- Pass truncated abstracts (≈600 chars) or the stage-6 knowledge-card summary
  for each citable reference into draft call 1.
- Split Intro + Related Work into its own call with a closed citation
  checklist and a coverage quota (cite ≥X% of the shortlist; config).
- Deterministic post-check: shortlist coverage + unique-cite count →
  `revision_directives` for stage 19 (already a channel), not just a warning.

**3. Structured outline (stage 16).** Pydantic schema, JSON output:
`section_plan[{section, bullets, citation_hints, figures}]`,
`related_work_clusters[{cluster, limitation_hypothesis, queries}]`,
`figure_plan`. Drafting consumes it per section; `citation_hints` feed item 5.

### P1 — add

**4. VLM in the figure path.** When `vision_model` is set, FigureAgent's
`CriticAgent` calls `VLMPlotCritic` on the rendered PNG (both exist); pass
chart images to the Results draft call via `llm/vision.image_message`.
Consider a default vision model when the provider catalogue marks one capable.

**5. Targeted citation resolution.** For each `citation_hints` entry, run a
single-result search through the existing `search_papers` + `verify.py`
(no new API), add verified hits to `candidates.jsonl` / `references.bib`
before drafting. Targets P0 references (datasets, baselines, metrics).

**6. Per-venue page limit + VLM layout pass.** Add `page_limit` to each
`templates/conference.py` entry; replace the hard-coded 10. After compile,
render pages to images, ask the vision model for overflow/float/table issues,
apply a layout-only fix, keep it only if it compiles and page count does not grow.

**7. LLM compile repair.** After `fix_common_latex_errors` fails, send the log
tail + offending lines to the LLM for a minimal patch; ≤2 attempts; keep only
if compile succeeds. Neither system has this.

### P1 — measure (prerequisite for trusting 1-7)

**8. Paper-quality eval harness.** Small, offline, in `scripts/` or `tests/`
marked `llm`:
- Citation F1 with P0/P1 split against a reference paper's bibliography
  (S2/OpenAlex ID resolution — reuse `verify.py`).
- Pairwise SxS judge, both orders, tie allowed, "do not favour length".
- Skeptical literature-review rubric with score caps.
- Fixture set: 10-20 arXiv papers reverse-engineered to idea + results
  (PaperWritingBench is not released). Decide: unpark `berb/assessor/` as the
  home, or delete it and start here.

### P2 — small

- Anonymity guard for submissions: strip author/affiliation/acknowledgement
  leaks before export (PO's `UNIVERSAL_NO_LEAKAGE_PROMPT`); check what
  stage 22 already does first.
- Add a year-match check to `title_similarity` resolution (keep 0.80).
- Confirm stage 23's pruned bib is fed back into a recompiled `paper.tex`
  (unverified).

## Suggested order

1 → 8 (minimal: SxS + citation F1) → 2 → 3 → 5 → 4 → 6 → 7.
Item 1 is self-contained and reuses the ensemble. Item 8 early so 2-7 are
measured, not assumed. PO's numbers are self-reported and LLM-judged (its own
lit-review autorater correlates weakly with humans, Pearson 0.28): treat them
as direction, not proof.
