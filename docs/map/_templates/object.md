---
type: object
cluster: {cluster}
universe: live
status: stub
verified: {date} at {commit}
entity: {path to the owning file}
---

# {Name}

{One sentence with the owning citation: `{full/path/from/root.py}`, `{symbol}`. If the product word and the file/type name differ, say both.}

## Why this shape

{The load-bearing why, not a field tour.}

## Shape

- {keys, constraints, or owning files; cite as `{full/path/from/root.py}`, `{symbol}`, never a line number}

## Connected to

- **owns:**
- **owned-by:**
- **joins:**
- **looks-like-but-is-not:**

## If you change this

- **Hits:** {callers, readers of its output, tests by full path}
- **Does not hit:**

{Only if a cited file is dirty: Checked against the working tree, which had uncommitted edits to `{file}`.}

## Surfaces

| Surface | Role |
|---|---|
| {who} | {reads / writes / none} |

## See

- Source: `{full/path/from/root.py}`
