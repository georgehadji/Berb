# Schema

Closed set. Change this file in the same commit as any practice change.

## Node types

| `type:` | Lives at | Template |
|---|---|---|
| object | `objects/<cluster>/<slug>.md` | `_templates/object.md` |
| process | `processes/<slug>.md` | `_templates/process.md` |

The effects index, `effects/CONTEXT.md`, is a single table by kind of change. It has no front matter and no template.

## Labels

- `cluster` (objects only): one of `pipeline-core`, `llm`, `literature`, `experiment`, `integrity-review`, `config-prompts`, `surfaces`.
- `universe` (objects only): `live` | `leftover` | `ghost`.
- `status`: `stub` | `verified` | `stale`.
- `verified`: a date and a commit, written `2026-12-26 at 017fba8`. Set it only when every citation on the card was opened at that commit.
- `entity` (objects only): path of the owning source file or package.
- `consumes`, `produces` (processes only): slugs of object cards.

## Citations

- Write the full path from the repo root, then the symbol, each in backticks, with a comma between: `berb/llm/client.py`, `LLMClient`.
- Do not write line numbers. They go wrong with the next edit; a symbol can be searched for.
- After a card has given a file's full path once, the short name is fine on that card, if only one file there has it.
- Files the program writes at run time, such as `cost_report.json`, are not citations.
- If a cited file had uncommitted edits when the card was checked, the card says so and names the file.

## Naming

Slugs are kebab-case. Cards are named for the code entity, with the product word in the first sentence if different. A slug may repeat in two clusters (`public-api`); link to such a card by path, not by `[[slug]]`.
