# Objects index

One line per noun: name, owner, universe, status. The clusters `pipeline-core`, `llm` and `literature` have cards; each card names the commit it was verified at. The other clusters are stubs: their paths exist, but their universe comes from the root `CLAUDE.md` and `.reachability-allowlist` and was not checked against source, unless the line says so.

## pipeline-core
- [stage](pipeline-core/stage.md): `Stage` enum, status, gate and rollback tables. `berb/pipeline/stages.py`. live, verified
- [runner](pipeline-core/runner.md): `execute_pipeline` (DAG levels, pivot). `berb/pipeline/runner.py`. live, verified
- [executor](pipeline-core/executor.md): `execute_stage` (input and output checks, gates). `berb/pipeline/executor.py`. live, verified
- [stage-impls](pipeline-core/stage-impls.md): the 23 stage functions and the registry. `berb/pipeline/stage_impls/`, `berb/pipeline/registry.py`. live, verified
- [checkpoint](pipeline-core/checkpoint.md): completed stages and heartbeat. `berb/pipeline/checkpoint.py`. live, verified
- [contract](pipeline-core/contract.md): `StageContract` and `CONTRACTS` (order and I/O). `berb/pipeline/contracts.py`. live, verified
- run status reader: `read_run_status`, one answer for dashboard, server and MCP. `berb/pipeline/run_status.py`. live, stub

## llm
- [llm-client](llm/llm-client.md): `LLMClient`, `MultiProviderLLMClient`. `berb/llm/client.py`. live, verified
- [llm-factory](llm/llm-factory.md): `create_llm_client` and the wrapper order. `berb/llm/__init__.py`. live, verified
- [smart-client-router](llm/smart-client-router.md): `SmartLLMClient` and `NadirClawRouter`, the only live router. `berb/llm/smart_client.py`, `berb/llm/nadirclaw_router.py`. live, verified
- [model-cascade](llm/model-cascade.md): `CascadingLLMClient`, off by default. `berb/llm/model_cascade.py`. live, verified
- [vision](llm/vision.md): image input and capability gate. `berb/llm/vision.py`. live, verified
- [cost-tracker](llm/cost-tracker.md): real spend accounting. `berb/llm/cost_tracker.py`. live, verified
- [public-api](llm/public-api.md): the `berb.llm.__all__` contract. `berb/llm/__init__.py`. live by contract, verified
- parked in `.reachability-allowlist` (revisit 2026-12-01, strike 1): `batch_api`, `speculative_gen`, `adaptive_temp`, `structured_outputs`, `eval_dataset`, `deepmind_client` in `berb/llm/`. leftover, stub
- `extended_router`: deleted 2026-09-02. ghost, stub
- not carded, in `berb/llm/`: `acp_client`, `deep_query_client`, `anthropic_adapter`, `openrouter_adapter`, `openrouter_models_data`, `presets`, `registry`, `pricing`, `output_limits`, `prompt_cache`, `cross_model`. stub

## literature
- [search-cascade](literature/search-cascade.md): search, dedup, ranking, cache, Perplexity top-up. `berb/literature/search.py`. live, verified
- [paper-model](literature/paper-model.md): `Paper`, `Author`, `cite_key`. `berb/literature/models.py`. live, verified
- [literature-stages](literature/literature-stages.md): stages 3 to 6. `berb/pipeline/stage_impls/_literature.py`. live, verified
- [citation-verify](literature/citation-verify.md): BibTeX verification at stages 17, 22, 23. `berb/literature/verify.py`. live, verified
- [advisory-screens](literature/advisory-screens.md): retraction and paper-mill screens. `berb/literature/retraction.py`, `berb/literature/paper_mill.py`. live, verified
- [novelty](literature/novelty.md): checks each hypothesis against published work; no stage reads its output. `berb/literature/novelty.py`. live, verified
- [pdf-ingestor](literature/pdf-ingestor.md): uploaded PDFs to candidate rows. `berb/literature/pdf_ingestor.py`. live, verified
- [public-api](literature/public-api.md): `berb.literature.__all__`, and which exported modules are actually wired. `berb/literature/__init__.py`. live by contract, verified
- targeted citations: stage 16 looks up missing papers, behind `writing.targeted_citations.enabled`. `berb/literature/targeted.py`. live, stub
- parked in `.reachability-allowlist` (revisit 2026-12-01, strike 1): `grey_search`, `searxng_client`, `full_text`, `specification`, `trends` in `berb/literature/`. leftover, stub
- live only by contract, with no importer outside `berb/literature/`: `citation_classifier`, `evidence_map`, `citation_graph`, `section_analysis`, `structured_notes`, `recency_filter`, `multimodal_search`. See the [public-api](literature/public-api.md) card, also for `fs_processor` and `fs_query`.
- not carded: `zotero_integration`, `perplexity_search`. stub

## experiment
- sandboxes (local, docker, ssh, colab): `berb/experiment/sandbox.py`, `berb/experiment/docker_sandbox.py`, `berb/experiment/ssh_sandbox.py`, `berb/experiment/colab_sandbox.py`. live, stub
- tree search: `berb/experiment/search/`. live, stub
- validator: `berb/experiment/validator.py`. live, stub
- plot verdict: `berb/experiment/plot_verdict.py`. live, stub
- code agent (the live one): `berb/pipeline/code_agent.py`. live, stub
- experiment repair: `berb/pipeline/experiment_repair.py`. live, stub
- parked: `compute_guard`, `progress`, `evolutionary_search`, `self_correcting`, `harness_template`, `evaluators/` in `berb/experiment/`. leftover, stub
- `react_agent`: `berb/experiment/react_agent.py`. ghost (dead and broken), stub
- the former code agent in `berb/experiment/`: deleted 2026-09-02. ghost, stub

## integrity-review
- 5 reviewers and Area Chair ensemble: `berb/review/ensemble.py`. live, stub
- review by several models, each serious comment checked blind: `berb/review/objections.py`, `panel.py`, `blind_check.py`, `support.py`, glue in `berb/pipeline/stage_impls/_objections.py`; `scripts/review_run.py` runs it on a finished run. live, off by default, stub
- score-gated revision loop: `berb/review/refinement.py`. live, stub
- claim manifests, evidence, citation anchors: `berb/integrity/`. live, stub
- paper verifier, hallucination detector, citation verifier (parked): `berb/pipeline/paper_verifier.py`, `berb/pipeline/hallucination_detector.py`, `berb/pipeline/citation_verification.py`. live, stub
- hidden evaluation (HCE): `berb/integrity/eval/hidden_eval.py`. leftover, stub

## config-prompts
- `load_config` and the config schema: `berb/config.py`. live, stub
- prompt catalogue: `berb/prompts.py` (`prompts.default.yaml` is generated from it). live, stub
- config examples: `configs/`, `config.berb.yaml`. live, stub

## surfaces
- CLI (`berb` entry point): `berb/cli.py`. live, stub
- server: `berb/server/`. live, stub
- MCP: `berb/mcp/`. live, stub
- dashboard: `berb/dashboard/`. live, stub
- copilot mode: `berb/copilot/`. leftover, stub. Nothing in `berb/` imports it. The reachability check does not report it, because `scripts/check_reachability.py` lists the package as an entry point.
- discovery loop (stages 7-15, off by default): `berb/research/discovery_loop.py`, `berb/pipeline/discovery.py`. live, stub
- rollback helpers (pivot and refine): `berb/pipeline/iterative.py`. live, stub
- bridges: `berb/metaclaw_bridge/` is live; `berb/mnemo_bridge/` and `berb/reasoner_bridge/` are parked. stub
