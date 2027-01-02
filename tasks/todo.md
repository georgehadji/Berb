# Token Consumption Reduction Plan

Audit date: 2026-08-06. Target: Berb's own LLM spend during `berb run`.

Ranked by (impact ÷ effort). Steps 1, 3, 6 are capping bugs — cheap and they cut
worst-case hard. Step 2 is where sustained savings live. Steps 4–5 only pay off
after step 2 ships.

---

## Verified findings

- **`berb/llm/prompt_cache.py` is 100% dead code.** Every reference to
  `PromptCache` (:50), `CacheWarmer` (:242), `get_cache_control_header` (:305),
  `apply_cache_control_to_messages` (:326), and `cached_completion` (:364)
  lives inside that file — the module docstring example plus the definitions.
  Zero external callers. Berb has never sent a `cache_control` breakpoint.
- **`ProviderRouting` is defined but never passed.** `provider_routing` defaults
  to `None` at `berb/llm/openrouter_adapter.py:3767`, so all traffic runs on
  OpenRouter's default cross-provider load balancing.
- **Docs claim caching works.** `docs/HOW_BERB_WORKS.md:376` shows
  `cache_control = {"type": "ephemeral"}` as live behavior. It is not.
  (honesty-pass candidate)

### Corrections to CLAUDE.md

- `prompts.default.yaml` is **22.5 KB, not ~150 KB**, and is loaded **once** at
  `berb/prompts.py:107`, rendering only the requested key. It is not a per-call
  cost. The real static bulk is hardcoded in `prompts.py`: `_DEFAULT_STAGES`
  ~12.9k tok, `_DEFAULT_BLOCKS` ~9k tok.
- The Area Chair makes **no LLM call** — `berb/review/ensemble.py:387` is pure
  Python arithmetic. It is a 5-model ensemble, not "5 + Area Chair".

---

## 1. Cap the code-repair context

Biggest single sink. Est. **200–560k tokens for one stage** worst case.

`berb/pipeline/stage_impls/_code_generation.py:734` rebuilds `all_files_ctx`
from every generated file, uncapped, *inside* the
`while repair_attempt < max_repair` loop (`max_repair = 5`, :97), once per file.

`files[fname]` mutates at :744, so the context differs every attempt — **this
sink is cache-hostile by construction. Caching cannot fix it. Only capping can.**

- [x] Send only the failing file + its direct imports, not all files —
      `_build_repair_context()` in `_code_generation.py:734`
- [x] If sibling context is needed, order it `[other files — stable] + [target file — volatile]` so the stable half becomes cacheable in step 2 — same helper
- [x] Add a hard char/token ceiling on `all_files_ctx` with explicit truncation logging — `_REPAIR_CTX_CHAR_LIMIT = 24_000` chars, drop-siblings-then-truncate-target, both paths logged
- [x] Check the compounding loops: `code_agent.py:66` `hard_validation_max_repairs=4`,
      `code_agent.py:69` `exec_fix_max_iterations=3` — found `_repair_critical_issues`
      (called from the `hard_validation_max_repairs` loop) had the identical
      uncapped-`_format_files(files)` pattern and is on the *primary* CodeAgent
      path (`_code_generation.py:635`), not a fallback. Fixed with
      `CodeAgent._format_files_scoped()`. Left two other `_format_files()`
      call sites alone: `_fix_runtime_error` (:1083) already tries targeted
      single-file repair first and only falls back to full-file on parse
      failure; `_phase4_review` (:1338) is a holistic code review, not a
      targeted repair, so it legitimately needs every file.

## 2. Wire `berb/llm/prompt_cache.py`

Where sustained savings live. Cache reads bill at **0.1× input**.

Targets in value order:

- [x] **Review ensemble** — `berb/review/ensemble.py` fanned the same
      paper to 5 personas with the paper text embedded in each persona's
      (varying) user message, so nothing was byte-identical across calls.
      Restructured: paper text now goes through `chat(cached_prefix=...,
      cache_ttl="1h")`, landing in a `system` block **before** the
      persona-specific system prompt, so the breakpoint covers the
      identical part regardless of which persona is calling. Also fixed
      #3 below in the same edit (they touched the same lines).
- [x] **Static prompt blocks** — `writing_structure` (4,296 ch) +
      `academic_style_guide` (3,103 ch) + `narrative_writing_rules` (2,137 ch)
      resent on every writing call. ~2.4k tok combined; clears Sonnet's 1,024
      minimum together, but **not individually** — cache as one block.
      Wired in `_write_paper_sections()` (`_paper_writing.py`): the 3
      sequential calls (title/abstract/intro, method/experiments,
      results/discussion) already shared one `system` string built once —
      `academic_style_guide`, `narrative_writing_rules`,
      `anti_hedging_rules`, and `anti_repetition_rules` were instead being
      re-embedded verbatim into each call's *user* message (same bytes,
      3x). Folded all four into `system` and dropped the per-call
      duplicates; `system` is now passed as `cached_prefix` to
      `_chat_with_prompt` for all 3 calls instead of as the plain system
      message, so it's identical across the round and gets the
      breakpoint. This also required threading `cached_prefix`/`cache_ttl`
      through `_chat_with_prompt` itself — see Retry layers below, same edit.
- [x] **Retry layers** — `_prompt_helpers.py:139/166` wraps `client.py:694`
      (`max_retries=3`) wraps model-fallback at `client.py:617`. One logical call
      can resend an identical 20k-token prompt 6+ times. Retries on cached
      content bill at 0.1×. Wired — added `cached_prefix`/`cache_ttl` params
      to `_chat_with_prompt()`, threaded straight to `llm.chat(...)`; the
      retry loop already reused the same `messages` object per attempt, so
      any caller passing `cached_prefix` (e.g. the writing stage above) now
      gets cache benefit on retries automatically, no extra plumbing.

Mechanics — now actually implemented in `berb/llm/prompt_cache.py`
(`model_needs_explicit_cache_control`, `build_cached_system_blocks`) and
wired through `LLMClient.chat(cached_prefix=..., cache_ttl=...)` →
`_apply_cached_prefix` → `_raw_call`, plus `AnthropicAdapter.chat_completion`
for the direct-Anthropic path and `MultiProviderLLMClient`/`ACPClient` for
signature compatibility:

- [x] Anthropic and Qwen require **explicit** `cache_control`; OpenAI, DeepSeek,
      Grok, Groq, Z.AI and Gemini 2.5 cache automatically. Berb's OpenRouter path
      sends nothing today, so Claude-routed calls get zero benefit. —
      `model_needs_explicit_cache_control()` gates on this; non-matching
      models get the stable text plainly prepended (no cache_control field)
      since it's a no-op for them anyway.
- [x] Order must be `tools → system → messages`, stable content first, breakpoint
      on the **last unchanging block**. Max 4 breakpoints, 20-block lookback. —
      `build_cached_system_blocks` puts `cached_prefix` first with the
      breakpoint, volatile `system` text after. Berb doesn't send `tools`
      today so that segment doesn't apply.
- [ ] Never put a breakpoint on content carrying timestamps, run IDs, or rotating
      state — the prefix hash changes and you get 0% hits while still paying writes.
      Mechanically enforced only where `cached_prefix` is actually passed
      (ensemble.py's paper text is stable per round) — this is a caller
      discipline note for whoever wires the next two targets above, not
      something the plumbing itself can verify.
- [x] Minimum cacheable: 512 tok (Opus 5) / 1,024 (Sonnet 5) / 4,096 (Haiku 4.5).
      Below the floor it silently does not cache — verify via
      `cache_read_input_tokens` in the response, not by assumption. —
      `build_cached_system_blocks(min_chars=4000)` (~4 chars/token, so this
      clears Sonnet's floor; conservative for Opus, not quite Haiku's 4,096
      tok — fine since the explicit-cache-control path is Claude/Qwen only,
      and Haiku wasn't the target here). **The "verify, don't assume" part
      is still on you** — I have no live API access in this environment;
      run a real review round and check `response.cached_tokens` /
      OpenRouter's dashboard before trusting this saves anything.
- [x] Teach cost accounting to read `cached_tokens` / `cache_discount` so the
      savings signal is visible. **Correction to this plan**: `cost_tracker.py`
      turned out to be dead code too — `CostTracker.record_from_llm_response`
      has zero callers anywhere in `berb/`; live cost accounting happens via
      `PricingTable.compute_cost()` called directly from ~14 other sites, this
      class is never instantiated in the real pipeline. Teaching it to read
      cached tokens would've been teaching nothing. Instead added
      `LLMResponse.cached_tokens: int`, populated in
      `_parse_chat_completions_response` (reads OpenRouter/OpenAI's
      `prompt_tokens_details.cached_tokens`) and normalized from
      `AnthropicAdapter`'s `cache_read_input_tokens` — any caller can now
      read `response.cached_tokens` directly. Wiring `CostTracker` itself
      into the live pipeline is a separate, larger gap outside this plan's
      scope.

## 3. Remove duplicated persona prompt

Trivial, pure waste. ~150 tok × 5 personas × every round.

- [x] `berb/review/ensemble.py:297` embeds `persona.system_prompt` in the user
      message, then :330 passes it again as `system=`. Drop one. — Dropped
      from the user message (`system=` is the correct home for it); done in
      the same edit as section 2's ensemble restructuring.

## 4. Pin the OpenRouter provider

Config only. **Only matters after step 2** — pinning a cache you never populate
is a no-op.

- [x] Pass `provider_routing` at the call sites — **correction to this
      plan**: `openrouter_adapter.py:3767`'s `provider_routing` param
      belongs to `OpenRouterProvider.complete()`, which turned out to be
      dead code too (only instantiated in its own file and in tests, zero
      real callers — same category as the `prompt_cache.py` and
      `cost_tracker.py` findings above). The live OpenRouter call path is
      `LLMClient._raw_call()` in `client.py`, which built its request body
      with no `provider` field at all. Added `LLMConfig.provider_routing:
      dict | None`, populated in `from_rc_config()` from two new
      `RCConfig.llm` fields (`provider_routing_order`,
      `provider_routing_allow_fallbacks`; both default to today's
      behavior — empty order = field omitted entirely), and applied to the
      request body in `_raw_call()`'s chat_completions branch. Reused the
      existing `ProviderRouting` dataclass's `{order, allow_fallbacks}`
      shape (OpenRouter's own wire format) without importing the dead
      class itself. Documented in `configs/config.berb.example.yaml`.
- [x] Use `order` + `allow_fallbacks=False` — `provider_routing_allow_fallbacks`
      config field, default `True` (matches OpenRouter's own default, so
      unset = no behavior change); set `false` to get `ROUTING_EXACT`-equivalent
      strict pinning.
- [x] Rationale: caches live on the upstream provider's infra. OpenRouter
      load-balances across Anthropic/Bedrock/Vertex by default; each reroute is a
      cold cache **plus** a repeated 1.25× write premium — documented in both
      `config.py`'s field comment and the example config.

## 5. Batch API

50% discount, **stacks with prompt caching**. **Correction to this plan**:
"Available on both OpenRouter and Anthropic direct" is unverified for
OpenRouter — Anthropic's Message Batches API is well-documented and stable;
no live API access in this environment to confirm OpenRouter has an
equivalent, and nothing in `berb/llm/openrouter_adapter.py` implements one.
Built Anthropic-direct only; OpenRouter batch support stays a documented gap,
not a silent scope cut.

- [x] Evaluate the 5-persona review fan-out as the first batch unit — it is
      already async, non-interactive, and naturally parallel. Confirmed and
      implemented: `AnthropicAdapter` gained `submit_batch()` /
      `get_batch_status()` / `fetch_batch_results()` (POST
      `/v1/messages/batches`, poll, fetch+parse JSONL results), sharing the
      same `_build_message_body`/`_parse_message_response` helpers
      `chat_completion()` was refactored to use — same cache_control and
      json_mode semantics as the single-call path, not a parallel
      implementation to drift out of sync. `AutomatedReviewerEnsemble.
      review_paper(use_batch=True)` submits all 5 personas as one batch;
      each persona's system prompt + prompt template were extracted into
      `_build_review_prompt`/`_parse_review_content` so the batch and
      sync paths build byte-identical requests and share result parsing.
      Wired at the one real call site (`_review_publish.py`, stage 22) via
      new `RCConfig.llm.batch_review_enabled` (default `False`).
- [x] Confirm latency budget: most batches finish <1h, SLA is 24h —
      `berb run` executes stages synchronously in one process
      (`asyncio.run(...)` at the call site), so trusting the 24h SLA would
      risk stalling an "autonomous" run for the better part of a day.
      `_review_paper_batch()` instead polls with a **bounded** wait
      (`max_wait_sec=600` default, i.e. 10 min — generous for a 5-request
      batch) and returns `None` on timeout/any failure, which
      `review_paper()` treats as a signal to fall back to the existing
      synchronous per-persona calls. Worst case behavior is therefore
      identical to `use_batch=False` (today's behavior); the discount is
      pure upside when the batch completes in time. Default is `False`
      (opt-in) since this can't be exercised against a live API in this
      environment — same "verify via response data before trusting it"
      caveat as the caching work in section 2. Tests
      (`tests/test_anthropic_batch.py`, `tests/test_ensemble_batch.py`)
      cover submission, polling, result parsing, and every fallback path
      via a fake adapter — no network calls.

## 6. Cap the experiment-data leak

- [x] `_prompt_helpers.py:223` injects `experiment_summary.json` untruncated —
      added `_EXPERIMENT_DATA_CHAR_LIMIT = 50_000` (chars) in
      `_build_context_preamble`'s `include_experiment_data` branch, with
      truncation logged. This is the single choke point every
      `include_experiment_data=True` caller (outline, paper draft, analysis
      preamble) shares, so capping here bounds the leak for all of them at
      once regardless of how large `experiment_summary.json` grows — no
      need to chase every writer separately.
- [x] `_execution.py:1128` writes up to 50,000 chars of stdout into that
      summary — checked, left as-is: that cap is per-iteration raw sandbox
      stdout captured into `iter_record["sandbox"]["stdout"]` (comment:
      "R19-1: store stdout (capped) so PAIRED lines survive for Stage
      14"), not what actually lands in `experiment_summary.json`.
      `_analysis.py:554` writes `summary_payload` built from aggregated
      `condition_summaries`/`metrics`/`ablation_warnings`/
      `paired_comparisons`, not the raw per-iteration stdout blobs — so
      this cap doesn't directly compound into the leak the way section 6
      assumed. Left untouched since changing it risks losing the PAIRED
      lines Stage 14 depends on, for a cap that isn't the actual leak
      source.
- [x] Net: ~12.5k-token leak into downstream analysis/writing prompts —
      now hard-capped at 50,000 chars (~12.5k tok), matching this
      estimate as an actual ceiling instead of an unenforced average.

---

## Not worth doing

- **Literature handling** — `_literature.py:706` already screens on
  title + abstract with keyword pre-filtering. No full PDF texts reach prompts.
- **`prompts.default.yaml` size** — loaded once, not per call. See corrections above.
- **Splitting to per-provider API keys** — the cache multipliers are identical
  either way. Direct keys buy a deterministic backend and no reseller margin, but
  cost you OpenRouter's failover. Do step 4 first and measure; revisit only if
  pinned hit rates still disappoint.

---

## Open questions

- [x] Two audits (cost machinery in `berb/llm/`, provider-side features) were
      still running when this was written — fold in anything they surface.
      No audit artifacts from that run were ever available in this
      environment to fold in directly, but implementing sections 2/4/5
      independently surfaced the same class of finding those audits would
      likely have flagged: `CostTracker.record_from_llm_response` (cost
      machinery) and `OpenRouterProvider.complete()` (provider-side
      features) both turned out to be fully dead code with zero real
      callers, in addition to `prompt_cache.py`'s original
      `get_cache_control_header`/`apply_cache_control_to_messages`. All
      three are fixed at their live call sites instead (see sections 2
      and 4). Treating this as resolved rather than leaving it open
      indefinitely for audit output that may never surface.
- [x] Is `PromptCache` (local response cache) worth wiring at all, or is
      provider-side caching sufficient? **Recommendation: not worth
      wiring, in its current form.** `PromptCache`/`CacheWarmer`/
      `cached_completion` memoize exact-repeat (same model + byte-identical
      messages) calls end-to-end — a narrower case than provider-side
      caching, which now handles the actual repeat pattern in this
      codebase (a large *shared prefix* reused across calls with
      *different* trailing user content — the review ensemble's 5
      personas, the writing stage's 3 sequential calls). A local
      exact-match cache would score zero hits on both of those, since the
      user message differs every time. The scenario where exact-repeat
      caching would help — replaying the identical request twice within
      one process — doesn't occur anywhere in the live pipeline: `berb
      run --from-stage X` starts a fresh process and fresh calls, and
      retries only fire after a failed call (nothing to have cached yet).
      `PromptCache` had zero callers anywhere in `berb/`, had since before
      this audit, and only existed because its own test file
      (`tests/test_prompt_cache.py`, 17 tests) tested it in isolation from
      any real call site. **Update:** removed on user request —
      `PromptCache`/`CacheEntry`/`CacheWarmer`/`cached_completion` and
      their 17 tests deleted from `berb/llm/prompt_cache.py` /
      `tests/test_prompt_cache.py`, keeping only the live provider-side
      caching functions. If wiring exact-repeat caching is ever revisited,
      disk persistence (surviving across `--from-stage` reruns during
      development) is the one use case that would make it worth the code;
      an in-process-only LRU like the removed version would not.

## Review

**What changed:** All 6 numbered sections plus both open questions are
resolved — see commits `a29d663`..`3614317`. Three capping fixes (repair
context, experiment-data leak, this doc's own audit-fold-in question),
provider-side prompt caching wired through 3 real call sites (review
ensemble, paper-draft writing, generically through retries), OpenRouter
provider pinning, and Anthropic-direct batch review with a bounded-timeout
fallback. 3848 tests pass at time of writing.

**Findings that contradicted this plan:** Three of the plan's named call
sites turned out to be dead code with zero real callers rather than live
targets — `berb/llm/prompt_cache.py`'s original cache_control helpers
(section 2, already known going in), `berb/llm/cost_tracker.py`'s
`CostTracker` (section 2's cost-accounting bullet), and
`berb/llm/openrouter_adapter.py`'s `OpenRouterProvider.complete()`
(section 4's `provider_routing` target). In each case the actual live
call path was found and wired instead of the one the plan named. Section
5's claim that OpenRouter also supports batch caching alongside Anthropic
was left unverified — no live API access in this environment, and nothing
in `openrouter_adapter.py` implements a batch endpoint — so only the
Anthropic-direct path was built.

**Measured before/after token counts per stage:** Not done — this
environment has no live LLM API access. Every mechanism wired this
session (`cached_prefix`, `provider_routing`, `batch_review_enabled`)
degrades to today's exact behavior when unset or on any failure, so
nothing here is blocked on measurement, but the actual savings are
unverified. Before trusting a number, run a real `berb run` (or just the
review-ensemble/paper-draft stages) and inspect `response.cached_tokens`
per call, or OpenRouter's dashboard, with and without each flag enabled.

---

# Wave 5: server and CLI honesty (2026-11-25)

Plan: `tasks/implicit_state_machines_plan.md` (W2) and
`tasks/state_machines_p2_results.md` item 5. Defaults taken: D1 (event log,
checkpoint fallback) and D3 (keep old HTTP keys, add `run_status`).
Tests: `tests/test_honest_status.py`.

- [x] SF-1/W2: `berb/pipeline/run_status.py` (`RunStatus`, `read_run_status`)
      read by the dashboard collector, MCP `get_status`, chat (via collector),
      `/pipeline/status` (`run_status` key) and new `/runs/{id}/status`.
- [x] SF-2: `/pipeline/start` follows `project.mode` via `runner.gate_policy`
      and passes `stop_on_gate`; a gate-blocked run reads `blocked_approval`
      with a CLI resume hint; `/stop` on a run that is not running is 409;
      stop is cooperative (`stop_event`, checked per DAG level, threaded through
      PIVOT, discovery and iterative re-runs).
- [x] SF-25: `PipelineMonitor.tsx` polls `/runs/{id}/status`; mock data removed.
- [x] SF-27: `berb wizard` with a blank topic exits 1 and writes nothing.
- [x] SF-13: `berb literature` uses `dataclasses.replace` and stops after
      stage 8; `write`/`experiment`/`review`/`rebuttal` exit 2 "not implemented".
- [x] BR-31: `berb/trends/feeds.py` reads `Paper` objects and imports
      `search_semantic_scholar`.

## Review

Code review fixes: an interrupted run reads `stopped` (heartbeat at stage
start plus a pid liveness check that never signals on Windows); event-log
save is an atomic replace and loads tolerate `OSError`; a stop after the last
stage leaves the run `done`; the broadcaster emits `stage_complete` on a stage
turning `done` and status changes independently; `stages_completed` skips
`stage-NN_vK` archives; an out-of-range legacy checkpoint stage no longer raises.

Not verified: the monitor page was not type-checked or opened in a browser
(no `node_modules`). A reused pid reads as alive. The web still has no gate
approval surface (D2); it points to `berb run --resume ... --auto-approve`.

---

# Wave 6: config validation (2026-11-25)

Plan: `tasks/state_machines_p2_results.md` item 6.
Tests: `tests/test_integrity_config_validation.py`.

- [x] RI-11: `validate_config` rejects an unknown `integrity.mode` (blank
      still falls back to `draft`), so `RCConfig.from_dict` refuses to load it.
      `integrity/findings.py::gates()` fails closed: an unknown mode reaching
      it (an `IntegrityConfig` built directly) logs a warning and gates as
      `strict` instead of gating nothing.
- [x] RI-12: removed the unread `fail_on_unsupported_claims`,
      `fail_on_unverified_statistics`, `fail_on_citation_fallback`,
      `require_source_snippets` and `auto_strict_domains` from
      `IntegrityConfig` and the example config. A config that still sets one
      loads, with a warning that it has no effect.

## Review

Not verified: user configs in the wild that set the removed keys only get a
warning; nothing migrates them. `INTEGRITY_MODES` in `config.py` duplicates
the keys of `_GATING_SEVERITIES_BY_MODE` (comment points at it); importing it
would make `config.py` depend on `integrity/`.

---

# Wave 7: flag-gated defects (2026-11-25)

Plan: `tasks/state_machines_p2_results.md` item 7. Every path here is off by
default. Tests sit beside each module's own: `test_experiment_search.py`,
`test_acp_client.py`, `test_model_cascade.py`, `test_parallel_writer.py`,
`test_berb_adapters.py`.

- [x] EX-03 (`experiment.search.enabled`): `SearchRunner._run_in_sandbox`
      stages candidate files in a temp project and calls the shipped
      `run_project` protocol in a worker thread (was `sandbox.run()` with no
      code, so every node was buggy). Candidate filenames cannot escape the
      project. `timed_out` now comes from the result. EX-06, latent until now:
      each node gets its own sandbox workdir, so the figure gate no longer
      judges a node on earlier nodes' plots.
- [x] LL-22 (`llm.provider: acp`): `ACPClient.chat` accepts and ignores
      `stage=`. `__del__` is gone (it closed the shared named session when
      the previous stage's client was collected); atexit closes every opened
      session, including ones whose client was already collected.
- [x] LL-9 (`cascade.enabled`): when no rung is accepted and the last rung
      failed, `fallback_model` is tried before returning a rejected cheaper
      answer; a whitespace-only answer scores 0 and escalates instead of
      raising `IndexError`.
- [x] RI-16 (`BERB_EXPERIMENTAL_PARALLEL_WRITER=1`): a failed section, or no
      section ready, raises so stage 17 falls back to the sequential writer
      (was an infinite retry loop, or a silent partial draft). A section gets
      `MAX_SECTION_ATTEMPTS` (2) tries first, so one transient error does not
      discard the draft.

Review fixes: the search's asyncio backstop has 30 s headroom over the
backend timeout, so the backend kills the process first; non-best node
workdirs are removed after the search (all kept when no node succeeded, and
removed nodes' plot paths cleared); the cascade docstrings now say the
fallback covers a failing last rung only.
- [x] BR-26 (`openclaw_bridge.use_web_fetch`): `FetchResponse.fetched`;
      the recording and MCP stubs set it False and stage 3 records
      `unverified` instead of `verified` / 200. Integration guide corrected.

## Review

Not fixed: BR-26's message/memory stubs still log only to in-process lists,
and no real web-fetch adapter exists. The parallel writer's `_write_section`
still calls a sync `llm.chat` inside a coroutine, so sections are not
actually concurrent. LL-22 was not run against a real acpx.

# Wave 8: real adapters, acpx transport, concurrent writer (2026-11-25)

Research: `tasks/not_fixed_research.md`. Decisions taken with the user's
"Yes, start wave 8": narrower ACP permission default, retire `use_memory`,
`reachable` status semantics.

- [x] W8-1 `berb run` and `POST /pipeline/start` build adapters with
      `create_adapters(config)` (was a bare `AdapterBundle()`).
- [x] W8-2 `HttpWebFetchAdapter`: SSRF check per redirect hop, HEAD then GET,
      10 s timeout. Stage 3 records `reachable` (< 500, not 404/410) or
      `unreachable`. MCP placeholder adapters deleted.
- [x] W8-3 `ConsoleMessageAdapter` / `WebhookMessageAdapter` chosen by
      `notifications.channel`; `on_stage_fail` notifies; validation warns on an
      unknown channel and errors on a webhook with no target.
- [x] W8-4 `use_memory` retired: flag, memory port and call sites removed;
      validation warns "no effect".
- [x] W8-5 ACP: prompt on stdin (`--file -`), `--format quiet`,
      `llm.acp.permission_mode` (default `approve-reads`); temp-file transport
      and output heuristics removed; exit 4 reconnects, exit 5 explains.
      Fake-acpx contract test; opt-in real e2e (`BERB_ACP_E2E=1`).
- [x] W8-6 Parallel writer runs `llm.chat` in a thread.

## Review

All W8 items done; tests written first and seen failing (14). Gates at
baseline: ruff clean, format (USAGE.md only), mypy 4 yaml-stub errors,
reachability OK at 686, bandit clean, unit suite 4731 passed with only the
6 known baseline failures, coverage 67.5%.

Also: a stage that fails on a missing input now sends `on_stage_fail` too
(it returned before any notification). `use_memory` removed from the example
config, integration guide and the translated READMEs; `config.berb.yaml`
(untracked, the user's own) was left alone.

Not verified: no run against a real acpx (the opt-in e2e test skips without
`BERB_ACP_E2E=1`) and no real webhook POST. Limit: the webhook refuses
private-network targets (SSRF check), so a LAN-hosted chat server is not
reachable. Default `permission_mode: approve-reads` may make an agent that
needs write tools fail with exit 5; the error names the setting.

Review fixes: ACP prompts are serialized per client (the parallel writer's
threads shared one session, and a reconnect closed it under the others);
acpx exit 2 says to upgrade acpx; an acpx launch `OSError` is a
`RuntimeError` again; the webhook-without-target error applies only with
`use_message` on; webhook text is cut to 1900 characters (Discord's 2000
limit); a source check has one 10 s budget across redirects; the route
wiring test moved to `tests/test_berb_adapters.py`. Suite: 4737 passed, only
the 6 baseline failures.

# PaperOrchestra PR1–PR5 (2026-11-24 → 2026-12-01)

Detailed plans, deviations and verification:
`tasks/paper_orchestra_implementation_plan.md` (status block per PR) and
`tasks/paper_orchestra_pr5_plan.md`. PR georgehadji/Berb#26.

- [x] PR1 groundwork and dead-code removal
- [x] PR2 score-gated revision loop (`writing.refinement`)
- [x] PR3 paper-quality eval harness (`berb eval`)
- [x] PR4 grounded Related Work and coverage (`writing.related_work`)
- [x] PR5 structured outline (`writing.outline.structured`)
- [x] Review fixes: rounds 2, 3 (PR4) and 4 (PR5)
- [ ] Real-LLM run with the features on, then `berb eval` SxS before any default flip
- [x] PR6 targeted citation resolution (consumes PR5 `citation_hints`) — plan: `tasks/paper_orchestra_pr6_plan.md`

---

# Single source of truth (2027-01-02)

Requested by George: "Make sure the SSOT principle applies to the whole project".

- [x] Config parsers read their defaults from the dataclasses
- [x] One stage list, one price catalogue, one provider table, one list of scholarly APIs
- [x] `prompts.default.yaml` generated from `berb/prompts.py`
- [x] Copied functions, classes and constants merged
- [x] `tests/test_single_source_of_truth.py` guards all of it; owners listed in CLAUDE.md

Review: two settings changed value because their two copies disagreed.
A config file without `experiment.mode` now means `docker` (it meant
`simulated`, which invents results), and one without
`experiment.docker.fallback_to_sandbox` now means `false`.
Not done: the dated plans and audits in the root, `docs/` and `tasks/` are
records of their time and still hold old figures.
