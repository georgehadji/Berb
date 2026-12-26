# Berb map

Edit map of `berb/`: the nouns, what each one touches, and which are actually wired. The source tree stays the truth; cards cite it.

Built on ICM (system map form). `objects/_index.md` says which nouns have a verified card and which are only a stub line.

## Where things live

| Path | What it holds |
|---|---|
| `CONTEXT.md` | how to walk the map, the three universes, how to check a card for age |
| `effects/CONTEXT.md` | what a kind of change hits, the easiest thing to miss, and the tests |
| `objects/_index.md` | one line per noun, with universe and status |
| `processes/` | how one stage runs, how a run resumes |
| `_meta/schema.md` | closed node types, labels, citation rule |
| `_templates/` | `object.md`, `process.md` starters |

## Route by what you need

| If | Go to |
|---|---|
| about to change X | `effects/CONTEXT.md` for the kind of change, AND X's card, "If you change this" (stub: search for callers yourself) |
| asked what X is | `objects/_index.md`, then its card, or the source path on its line |
| asked how a run moves | `processes/run-one-stage.md`, `processes/resume-a-run.md` |
| deciding if code is live | `.reachability-allowlist`, then `python scripts/check_reachability.py` |
| need the old architecture prose | `docs/CODEBASE_MIND_MAP.md`; do not copy it here |

## Names that collide

- Berb = ARC = AutoResearchClaw = ResearchClaw: one project, renamed over time.
- Config file: `berb init` writes `config.arc.yaml` (`berb/cli.py`, `cmd_init`); `berb run` searches `config.arc.yaml`, then `config.yaml` (`berb/config.py`, `CONFIG_SEARCH_ORDER`). `config.berb.yaml` is never searched; only `berb literature` defaults to it (`berb/cli.py`, `cmd_literature`).
- `Stage`: the pipeline enum is in `berb/pipeline/stages.py`; `berb/llm/output_limits.py` has its own.
- `get_cost_tracker`: real spend is in `berb/llm/cost_tracker.py`; `berb/metrics/reasoning_cost_tracker.py` is another tracker.
- `Paper`: the pipeline uses `berb/literature/models.py`; `berb/literature/citation_graph.py` has its own.
- `public-api.md`: two cards, one in `objects/llm/`, one in `objects/literature/`.
- Root `*_plan.md`, `*_audit_report*.md`, `IMPLEMENTATION_*.md`: history, not spec. Treat as ghost.
