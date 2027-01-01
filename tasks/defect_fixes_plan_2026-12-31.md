# Plan: fix the 39 defects of the 2026-12-31 hunt

Written 2026-12-31. Status: approved, PRs 1 to 5 are merged, PR 6 is built. Starting point: `main` at
`dc9bf36`.

The defects, their evidence and a tested patch are in
`Berb-defect-hunt-2026-12-31/` beside the project (`report.md`, `fixes.patch`).
This plan uses the same IDs. It says how to bring the fixes in, what to change
in the patch first, and which design each module gets.

## Goal

All 39 defects fixed in six small pull requests. Each one can be reviewed,
merged and reverted on its own.

## What planning found: the patch is not complete

The patch applies cleanly and its tests pass. Comparing it with the edit map
(`docs/map/effects/CONTEXT.md`) and with the rest of the code showed five gaps.

| # | Gap | Evidence | Goes into |
|---|---|---|---|
| 1 | B2 changes how titles are compared, but old citation verdicts are cached per user without expiry. Wrong "verified" verdicts would stay. | Two different titles, `BERT 在医学影像中的应用` and `BERT 金融风险预测`, score 1.0 today and 0.5 with the fix | PR 4: raise `_CACHE_VERSION` in `literature/verify.py` to `v4` |
| 2 | The keyword flaw of G3 and G6 exists in four more places. | See the next table | PR 5 |
| 3 | The citation count in the draft check reads only `[key]`, never `[key1, key2]` or `[key1; key2]`. It can ask for more references although there are enough. | The pattern in `_paper_writing.py:1340` finds 1 of 5 keys in a sample text | PR 2 |
| 4 | G1 removes the secrets in the caller, not in the function that writes the file. A second caller would leak them again. | `audit/reproducibility.py` writes whatever it receives | PR 1 |
| 5 | Two of the new test files mix areas that land in different pull requests, and most do not follow the rule that test files mirror module names. | `test_agents_and_packaging.py`, `test_literature_matching.py` | All |

Gap 2 in detail. These defects are not among the 39. The report lists only the
second one, as an unproven suspicion.

| Place | What happens today |
|---|---|
| `data/__init__.py`, `load_seminal_papers` (stage 4) | "Early diagnosis of sepsis in intensive care" gets four papers it has no use for: group normalization, PPO, DQN and SAC. The keywords `RL` and `GN` are found inside "early" and "diagnosis". |
| `domains/detector.py`, `_keyword_detect` | "Heart disease prediction from wearables" is classed as a physics simulation, because "disease" contains `ase`. |
| `stage_impls/_code_generation.py`, `_rl_keywords` and `_llm_keywords` (stage 10) | "Better support for small farmers" counts as reinforcement learning, because "support" contains `ppo`. Found by applying the same test to the lists, not by running the stage. |
| `agents/figure_agent/planner.py`, `_detect_domain` | "Organ allocation" counts as a generative-model topic. Found in the same way. |

## Rules the fixes must follow

- **The guarantee is kept where it is owned.** A fix goes to the module that
  promises the behaviour, not to the place where the damage shows.
- **Reuse before new code.** `safe_subprocess_env`, `parse_llm_json`,
  `bracket_cite_keys`, `model_pins_temperature` and the cost tracker already
  exist. The only new module is `berb/utils/keywords.py`, because its function
  has seven users in four packages.
- **Dependencies keep their direction.** `utils`, `llm` and `literature` do not
  import `pipeline`. Stage code keeps file access and error handling; the rules
  it applies stay in pure functions.
- **Existing seams stay.** No new class hierarchy, protocol, config section or
  dependency. The public contracts `berb.llm.__all__` and
  `berb.literature.__all__` do not change.
- **A new parameter of `execute_pipeline` or `_handle_pivot`** must also reach
  the three recursive calls, or it is lost after the first pivot.

## Modules, paradigms and patterns

| Module | Defects | Paradigm | Pattern | Why it fits |
|---|---|---|---|---|
| `audit/reproducibility.py` | G1 | Pure recursive function | Sanitise at the output boundary | There is one writer of the config, so no caller can forget the step |
| `experiment/sandbox.py`, `figure_agent/renderer.py` | D4, G2 | Pure function over an allowlist | One factory for the environment of generated scripts | A new API key is withheld by default |
| `web/_ssrf.py` | B3 | Pure predicate | Guard clause, allow only public addresses | A list of forbidden ranges is never complete |
| `experiment/ssh_sandbox.py`, `docker_sandbox.py` | D2, D3, D5, D6 | Pure command builders | Probe, then fall back | The builders return strings, so tests run them locally without a server |
| `templates/converter.py` | B1, F1, F5, F6, F7 | Functional text pipeline | Mask and restore: code blocks, table rows and formulas are units | Each rule sees only the text it is meant for |
| `pipeline/paper_verifier.py`, `_archive.py` | F2, F3 | Pure functions | Normalise first, then parse | The comparison itself stays strict, so invented numbers are still caught |
| Citation keys in `_citations.py`, `_export.py`, `_paper_writing.py` | B1, gap 3 | Pure function | One shared parser, `bracket_cite_keys` | The rule for reading a citation is written once |
| `pipeline/code_agent.py`, `_io_helpers.py` | C1, C5 | Pure parsing, small object methods | Strict reading first, tolerant reading as fallback | Named files are certain; an unnamed block is a guess |
| `stage_impls/_execution.py` | C2, C3 | Imperative shell with pure predicates | Guard clause; syntax tree instead of text search | Whether a script runs by itself is a question of structure |
| `experiment_repair.py`, `experiment/validator.py` | C4, C6 | Pure functions | None needed | Local corrections |
| `llm/registry.py` | A1 | Declarative data | Table plus predicate | The existing place for models with a fixed temperature |
| `llm/anthropic_adapter.py`, `llm/client.py` | A1, A4, A6 | Objects | Adapter, attached by one factory method | Primary and fallback client cannot drift apart again |
| `llm/nadirclaw_router.py`, `pipeline/_helpers.py` | A3, A5 | Pure functions | Reuse of `parse_llm_json` for A5 | Fenced replies are already handled there |
| `literature/verify.py`, `search.py`, `retraction.py` | B2, B4, B5 | Pure functions and a lookup table | Versioned cache key | The project's own way to retire old verdicts |
| `utils/keywords.py` | G3, G6, gap 2 | One pure predicate, `mentions` | Shared rule | Seven callers, one definition of "the topic mentions this word" |
| `figure_agent/orchestrator.py`, `critic.py`, `codegen.py` | G4, G5 | Bounded loop | Evaluator and optimiser with an explicit end state | A rejected figure needs an outcome, not only a log line |
| `pipeline/discovery.py` | E2, E4, E6 | Closure over immutable config | Strategy: the injected `TaskExecutor` stays | `dataclasses.replace` gives each branch its own topic without shared state |
| `pipeline/runner.py` | E1, E3, E5 | Imperative shell | State machine; the checkpoint is the only record of progress | A resumed run and a fresh run take the same path |

Deliberately left out: a "repair strategy" class family, a number type, a
citation model, a keyword matcher object and a new network-isolation setting.
None is needed to fix a defect.

## Changes to the patch before it goes in

- [x] **G1.** Move `_without_secrets` from `packaging.py` to
      `audit/reproducibility.py` and call it on
      `json.loads(json.dumps(config, default=str))`, just before the file is
      written. The tuple case then disappears, and `packaging.py` stays unchanged.
- [x] **A4.** Add one private method to `LLMClient` that attaches the adapter.
      `from_rc_config` and the fallback loop both call it, instead of repeating
      the block.
- [x] **B1.** In `_citations.py` and in the bibliography pruning of `_export.py`
      (line 965), use `bracket_cite_keys` instead of a regular expression of
      their own. The two places that rewrite text keep theirs, because they need
      positions.
- [x] **Gap 3.** Use `bracket_cite_keys` in `_paper_writing.py:1340`. The file
      already imports it.
- [x] **B2.** Raise `_CACHE_VERSION` to `v4` and extend the comment above it.
- [x] **Gap 2.** Use `mentions` in the four places. Two keywords need care:
      `phi-` must become `phi`, or "Phi-3" is no longer found, and `omics` no
      longer matches inside "genomics". That word has its own entry; check that
      "proteomics" and similar words still find a domain.
- [x] **Tests.** Move each test to the file of its module, as listed below.

## Pull requests

The six groups touch different source files, so their order is free. This order
puts the most harmful defects first. Each branch starts from the current
`origin/main`.

### PR 1: secrets and sandboxes, `fix/secrets-and-sandboxes`

G1, G2, B3, D2, D3, D4, D5, D6.

- [x] Take over `sandbox.py`, `ssh_sandbox.py`, `docker_sandbox.py`, `_ssrf.py`
      and `renderer.py` from the patch; write G1 as described above.
- [x] Keep G2 and D4 together. Without the `USERPROFILE` entry of D4, Matplotlib
      on Windows still works in the filtered environment, but it rebuilds its
      font cache for every figure.
- [x] Tests: `test_audit_reproducibility.py` (G1), `test_figure_agent.py` (G2),
      `test_security_fixes.py` (B3), `test_ssh_and_colab_sandbox.py` (D2, D3,
      D5), `test_sandbox_security_gate.py` (D4), `test_berb_docker_sandbox.py`
      (D6). Keep one test that packages a whole run and searches for the key.
- [ ] Optional, with your approval, because it downloads and builds the
      experiment image: Docker is running on this machine, so D3 and the
      suspected D1 can be tried for real. If D1 is confirmed, fix it here.

### PR 2: paper output, `fix/paper-output`

B1, F1, F2, F3, F5, F6, F7 and gap 3.

- [x] Take over `converter.py`, `paper_verifier.py` and `_archive.py`; adapt
      `_citations.py`, `_export.py` and `_paper_writing.py` as described above.
- [x] Use one table of number notations (range, typographic minus, thousands
      separator, invented value) for the tests of F2 and F3, so the check and
      the table cleaning cannot disagree.
- [x] Tests: `test_berb_templates.py` (F1, F5, F6, F7), `test_paper_verifier.py`
      (F2), `test_stage_export.py` (B1, F3), `test_early_stage_artifacts.py`
      (stage 23 part of B1), `test_berb_executor.py` (gap 3).
- [x] Convert the saved papers of runs A, A2, B, B2 and C with the old and the
      new converter and read every difference. This costs nothing.

Changed while building:

- The patch read `10,000` as one unknown number. That would have blocked the
  export of run B and removed the number from the tables of run A2. A whole
  number is now joined only if the run produced it; otherwise its parts are
  judged, as before.
- The patch did not cover ranges in table cells: a correct `0.8123-0.8456`
  was still damaged. The table cleaning now checks both ends. Ranges of whole
  numbers, such as seeds 21-25, are left alone.

### PR 3: generated experiment code, `fix/generated-code`

C1 to C6.

- [x] Take over `code_agent.py`, `_io_helpers.py`, `_execution.py`,
      `experiment_repair.py` and `validator.py`.
- [x] Tests: `test_code_agent.py` (C1), `test_experiment_results_flow.py` (C2,
      C3), `test_experiment_repair.py` (C4, replaces `test_long_code_truncated`),
      `test_berb_executor.py` (C5), `test_berb_validator.py` (C6).

Changed while building:

- C1 uses `_extract_rewrite`, which stage 10 already had. It moved to
  `_io_helpers.py`.
- C2 also covers stage 14 and the paper's metrics block. Both read the log of
  stage 13 themselves and could still report the number of a crashed run.
- C3 missed a rewrite that only defines a new `main()`, one that calls
  `result = main()`, and one that calls only a helper at the top. An old script
  that starts with `def main()` was never found at all.
- C5 in the patch read a reply with a `bash` block before the `python` block out
  of step and returned the prose between them. Blocks of every language now match.
- C2 was also present in stage 12, the runner for remote modes and the repair
  loop. A crashed run now has no metrics there either; its output is kept.

### PR 4: models and literature, `fix/models-and-literature`

A1, A3, A4, A5, A6, B2, B4, B5 and gap 1.

- [x] Take over the `llm/` and `literature/` files and `_helpers.py`; adapt A4
      and B2 as described above.
- [x] Tests: `test_model_registry.py` and `test_anthropic_adapter_caching.py`
      (A1, A6), `test_smart_client_seam.py` (A3), `test_berb_llm.py` (A4),
      `test_honest_status.py` (A5), `test_berb_citation_verify.py` (B2 and the
      cache version), `test_literature_retraction.py` (B4),
      `test_berb_cache.py` (B5).
- [ ] Optional, with your approval: one short call to a current Claude model
      through the direct Anthropic provider. It is the only way to confirm A1,
      and it needs an Anthropic key.

Changed while building:

- **B4 had the same gap as B2.** Resolved retraction records are cached for 30
  days, so a withdrawn paper already looked up would have stayed "clean". The
  cache name is now `retraction_status_v2`.
- **B2 on the saved runs.** Of 886 saved titles one contains non-Latin text; no
  comparison of two saved titles changes its result. All 5,311 saved JSON texts
  are read the same as before A5.

### PR 5: topic detection and figures, `fix/topic-and-figures`

G3, G4, G5, G6 and gap 2.

- [x] Take over `utils/keywords.py`, `_domain.py`, `selector.py`, `surveyor.py`,
      `codegen.py`, `critic.py` and `orchestrator.py`; add the four places of
      gap 2.
- [x] Compare the detected domain before and after for the topics of the saved
      runs and about 30 sample topics, and read every change. Some topics are
      meant to change; none may lose a domain it names in plain words.
- [x] Tests: new `test_keywords.py` (the rule and G3), `test_benchmark_agent.py`
      (G6), `test_figure_agent.py` (G4, G5, planner),
      `test_domain_detector.py` (detector), `test_early_stage_artifacts.py`
      (stage 4 papers).

Changed while building:

- **The critic's number check (G4) asked the wrong question.** It rejected any
  chart that left out more than half of the primary values, so a chart of a
  subset or of another metric failed although its numbers were real. Once
  rejected figures are dropped, that would have removed good charts. It now asks
  whether most plotted values exist in the results, also rounded or in percent.
  In the saved runs it had rejected 14 of 46 figures on the old rule; every
  saved script that parses passes the new one. With hundreds of result values
  in a run, an invented two-decimal number can match one by chance.
- **Rejected files leave `charts/`.** Later stages take every PNG there, so
  removing the manifest entry was not enough. They move to `charts/rejected/`.
- **The critic's model now sees the whole script.** It was cut at 3,000
  characters, and the model then rejected scripts as "incomplete".
- **The keyword rule handles more names:** `Qwen2.5`, `GPT2`, `BERTScore` and
  `TinyLlama`. New keywords keep `proteomics` and similar words, `druggable` and
  `hypergraph` in their domains.
- **A fifth place had the flaw of gap 2:** `detect_frameworks` loaded the LoRA
  documentation for "exploration". It uses `mentions` too.
- **Domains before and after.** 42 topics compared, 12 changed, all of them
  corrections, such as "economics", which counted as biology through "omics".

### PR 6: discovery loop, `fix/discovery-loop`

E1 to E6. The six fixes depend on one another and land together. The loop is
off by default, so this one is the least urgent.

- [x] Take over `runner.py` and `discovery.py`.
- [x] Check that `to_stage` and `stop_on_gate` reach all three recursive calls.
- [x] Tests: `test_discovery_pipeline.py` (new, for `pipeline/discovery.py`),
      with the edits to `test_discovery_loop.py` and `test_cost_accounting.py`.
- [x] Update `docs/map/objects/pipeline-core/runner.md`: its second step says
      that the loop runs before the first level. After E1 it runs when stage 7
      is due.
- [x] Do not switch the loop on. That needs a paid run and your approval.

Changed while building:

- **The loop needs automatic gate approval (E3).** With gates that wait for a
  person, every direction would stop at stage 9 after paying for stages 7 and 8,
  and none could win. The loop is now skipped with a warning in that case.
- **A stop request ends the run before stage 7.** The prepared patch still ran
  stage 7, and it saved directions that never ran as dead ends.
- **Ranking (E4).** Only the run's metric, or `primary_metric`, is compared. A
  direction without a metric counted as 0.0 and would have won when minimizing.
- **Traces** go back to the run's own directory after the loop.

## Checks for every pull request

- [ ] Each new test fails without its fix and passes with it.
- [ ] Full suite in parallel groups, `-m "not slow and not e2e and not llm"`,
      compared with the baseline: 2 failures and 4 errors exist on this machine
      without any change.
- [ ] `ruff check`, `ruff format --check` (0.15.22, as in CI), `mypy`, and
      `check_reachability.py` with the flags from `ci.yml`. The ceiling of 686
      stays.
- [ ] Update the map cards that describe changed behaviour, and tick the items
      here.
- [ ] Commit, push and open the pull request only when you ask for it.

## Decisions for you

1. **SSH without network isolation (D2).** Recommendation: run with a warning,
   as in the patch. This is what the code already does when `unshare` is
   missing, and `ssh_remote.use_docker` exists for those who need isolation.
   The alternative is to refuse. It matches the Docker mode, which refuses by
   default when Docker is missing, but on servers that forbid isolation to
   ordinary accounts no experiment could run without Docker.
2. **Rejected figures (G4).** Recommendation: drop them and name them in a
   warning. The critic rejects a figure for numbers that do not match the
   results and for serious faults in its text or appearance. The alternative is
   to keep them, marked as doubtful.
3. **The extra defects (gaps 2 and 3).** Recommendation: include them. They are
   the same mistakes as G3 and B1, and the shared functions already exist.

## Not in this plan

- The unproven suspicions in section 4 of the report, except D1 and
  `domains/detector.py`.
- The areas the hunt did not cover: most of `_paper_writing.py`,
  `hallucination_detector.py`, `compiler.py`, `integrity/` and most of
  `review/`.
- `presets/auto_detect.py`, which has the same keyword flaw. Nothing outside
  its own package imports it.
- A paid run of the whole pipeline.

## Undoing it

There are no data migrations. Reverting a pull request restores the old
behaviour. After a revert of PR 4 the old citation cache is used again, because
its files are left in place.
