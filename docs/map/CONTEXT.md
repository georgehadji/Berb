# How to walk the map

1. Read `CLAUDE.md`. If you are about to change something, go to `effects/CONTEXT.md`; otherwise go to `objects/_index.md`.
2. Pick the one line for your noun. A verified line links to its card. A stub line names the owning path; open that source.
3. Cards cite a file path and a symbol, not line numbers. Search for the symbol in the file. If a comment and code disagree, code wins.

`[[slug]]` in a card means another card in the same folder, or one in another folder that `objects/_index.md` links. For the two cards named `public-api.md`, cards use a full link instead.

## Is a card out of date?

A verified card carries the commit it was checked at. See what changed since, in the files the card cites:

```bash
git diff --stat 017fba8 -- berb/pipeline/checkpoint.py berb/cli.py
```

Put the card's own commit and cited files there. No output means the card still stands. With output, read the diff and compare the card's claims before relying on them. Then correct the card and its `verified` line, or set `status: stale`.

The command also shows uncommitted edits. A card that was checked against such edits says so and names the files; for those files some output is expected.

## Universes

| Universe | Meaning | Where decided |
|---|---|---|
| live | wired, reachable from `berb run` or `berb serve` | `scripts/check_reachability.py` |
| leftover | present but unused; most are parked on a 90-day clock (PARK) | `.reachability-allowlist` |
| ghost | named or filed but deleted or broken | allowlist CLOSED notes, root `CLAUDE.md` |

The public API packages `berb.llm` and `berb.literature` are live by contract (`__all__`, `tests/test_public_api_contract.py`) even where no internal caller exists.

## Status values

`stub` (one line, no card), `verified` (has a date, a commit and citations), `stale` (known or suspected to be out of date). `objects/_index.md` shows the status of each noun.

## Not covered yet

Inbound consumers (external configs, scheduled jobs, other repos, `berb-*` skills pointing at `berb/` paths) are unrecorded. Add them to the card they land on when the owner supplies them.
