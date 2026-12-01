# PR1 review fixes (7 findings)

Status: approved by the request "draft a plan to fix all … then start PR2".
Source: `/code-review high` of commit `b09f36b` (branch `feat/po-pr1-groundwork`).
Parent plan: `tasks/paper_orchestra_implementation_plan.md`.

Rules: fix each at the layer that owns the concern; no new abstractions; one
commit; the existing suite stays green.

| # | Finding | Root cause | Fix | Where |
|---|---|---|---|---|
| 1 | Vision pre-check reads `primary_model`, but `LLMClient.chat` walks `_model_chain` and already calls `ensure_vision_capable(m)` per model (`client.py:681-690`) | The check lives in the wrong layer | **Delete** `_model_is_text_only` and the drop-images branch. `_chat_with_prompt(images=)` only builds the multimodal message; the client fails over to a vision model or raises. PR7/PR8 callers already fail open (`try/except`, fall back to text). Update docstring and tests | `pipeline/_prompt_helpers.py`, `tests/test_chat_with_prompt_images.py` |
| 6 | "Warn once" docstring vs warn every call | Same code as #1 | Removed with #1 | — |
| 2 | Docs and comments still describe the deleted 16-22 loop | PR1 changed the file's role, not its mentions | Reword each mention: the 16-22 loop was removed; `iterative.py` now holds rollback helpers; PR2 adds the in-stage 18-19 loop | `CLAUDE.md:114`, `berb/config.py:181`, `berb/pipeline/discovery.py:11`, `berb/research/discovery_loop.py:3`, `berb/research/__init__.py:3`, `configs/config.arc.example.yaml:31`, `docs/map/objects/pipeline-core/runner.md:32-37`, `docs/map/objects/_index.md:70` |
| 3 | `visualize.py:790` reads `iteration_summary.json`, which nothing writes | Writer deleted in PR1 | Repoint to PR2's `revision_log.json` (per-round `after.overall` scores). Done in PR2 so the reader never points at nothing. Until then the branch is inert | `experiment/visualize.py` (PR2) |
| 4 | `review/ensemble.py` lazily imports private `pipeline._helpers` | Parser lives in the wrong package | Move the fence-tolerant parser to `berb/utils/json_parse.py` (`utils/` already holds `sanitize`, `atomic`, `thinking_tags`). `pipeline._helpers.parse_llm_json` re-exports it; the ensemble imports `berb.utils.json_parse` at module level. Delete the wrapper's lazy import | `berb/utils/json_parse.py` (new), `pipeline/_helpers.py`, `review/ensemble.py`, `tests/test_parse_llm_json.py` |
| 5 | `personas=[]` gives a zero-reviewer ensemble | `is not None` check | Raise `ValueError` on an empty sequence | `review/ensemble.py`, `tests/test_ensemble_personas.py` |
| 7 | Bracket regex over/under-matches | Shape-only match with no knowledge of the bibliography | `conserved_tokens(before, after, *, known_keys=None)`. When given, bracket matches are kept only if in `known_keys`; `\cite{}` is unaffected. Default `None` keeps PR1 behaviour. Stage 19 (PR2) passes the keys from `references.bib` via `parse_bibtex_entries` | `integrity/revision_guard.py`, `tests/test_integrity_revision_guard.py`; stage-19 call in PR2 |

## Order

1. #4, #5, #1/#6, #2 and the #7 API: one commit `fix(paper): PR1 review findings`.
2. The #7 stage-19 call site and #3 land inside PR2.

## Gates

`pytest` on touched test files plus the full fast suite; `ruff check`;
`ruff format --check` only on touched `.py` files (local ruff is 0.17.6, CI
pins 0.15.22 and the local one rewrites unrelated markdown); mypy; reachability.
