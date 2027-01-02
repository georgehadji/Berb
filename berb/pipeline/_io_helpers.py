"""File I/O helpers for the pipeline executor.

Extracted from _helpers.py — all functions re-exported from _helpers.py
for backward compatibility.

# Author: Georgios-Chrysovalantis Chatzivantsidis
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

from berb.experiment.julia import JULIA_MAIN, SOURCE_SUFFIXES

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Artifact I/O
# ---------------------------------------------------------------------------


def _read_prior_artifact(run_dir: Path, filename: str) -> str | None:
    """Read the contents of a prior stage artifact from any stage directory.

    Searches all ``stage-*/`` directories in reverse order (most recent first)
    for the given filename.  Directory matches (e.g. ``"experiment/"``) are
    returned as a path string rather than read as text.
    """
    found = _find_prior_file(run_dir, filename)
    if found is None:
        return None
    if found.is_dir():
        return str(found)
    return found.read_text(encoding="utf-8")


# stage-NN (live), stage-NN_vK (archived by a PIVOT/REFINE rollback, see
# iterative._version_rollback_stages) and stage-NN_repair_vK (repair attempts).
_STAGE_DIR_RE = re.compile(r"^stage-(\d+)(?:_(v|repair_v)(\d+))?$")
_KIND_RANK = {"repair_v": 2, None: 1, "v": 0}


def _stage_rank(path: Path) -> tuple[int, int, int]:
    """Sort key ranking a path by the stage directory it lives in.

    Within one stage: repair attempts (newest first, as before), then the live
    ``stage-NN``, then rollback archives ``stage-NN_vK`` (newest first). A
    plain string sort ranks ``stage-08_v1`` above ``stage-08``, so after a
    PIVOT readers picked the pre-pivot artifact (PC-5, SI-03). Use with the
    caller's existing ``reverse`` flag. Paths outside a stage dir rank lowest.
    """
    for part in reversed(path.parts):
        m = _STAGE_DIR_RE.match(part)
        if m:
            num, kind, version = m.groups()
            return (int(num), _KIND_RANK[kind], int(version or 0))
    return (-1, -1, -1)


def _is_archived_stage_path(path: Path) -> bool:
    """True if *path* lies in a rollback archive ``stage-NN_vK``.

    Aggregators that should only see the current attempt filter these out.
    """
    for part in reversed(path.parts):
        m = _STAGE_DIR_RE.match(part)
        if m:
            return m.group(2) == "v"
    return False


def _is_from_dropped_hypothesis(run_dir: Path, path: Path) -> bool:
    """True if *path* was archived by the last PIVOT, or before it.

    Its results belong to a hypothesis the run gave up, unlike a REFINE's archives.
    """
    try:
        history = json.loads((run_dir / "decision_history.json").read_text(encoding="utf-8"))
        last_pivot = max((h["attempt"] for h in history if h["decision"] == "pivot"), default=0)
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return _is_archived_stage_path(path) and _stage_rank(path)[2] <= last_pivot


def _find_prior_file(run_dir: Path, filename: str) -> Path | None:
    """Locate a prior stage artifact file by filename.

    Prefers the highest stage number, and within a stage the live directory
    over its rollback archives (see :func:`_stage_rank`).
    """
    found = None
    if not run_dir or not run_dir.is_dir():
        return None
    candidates = sorted(run_dir.glob("stage-*/" + filename), key=_stage_rank, reverse=True)
    found = candidates[0] if candidates else None
    if found is None:
        candidates = sorted(run_dir.glob("stage-*/*/" + filename), key=_stage_rank, reverse=True)
        found = candidates[0] if candidates else None
    if found is None:
        candidates = sorted(run_dir.glob(filename), reverse=True)
        found = candidates[0] if candidates else None
    return found


def _read_beside_hypotheses(run_dir: Path, filename: str) -> str:
    """*filename* from the directory of the current hypotheses, or "".

    A plain artifact search would fall back to the report on hypotheses that a
    PIVOT has dropped.
    """
    hypotheses = _find_prior_file(run_dir, "hypotheses.md")
    path = hypotheses.with_name(filename) if hypotheses else None
    return path.read_text(encoding="utf-8") if path and path.is_file() else ""


# Stage 16 writes merged copies of stage 4's files.
TARGETED_MERGE_FILES = ("candidates.jsonl", "references.bib", "targeted_citations.json")


def _drop_targeted_merge(run_dir: Path) -> None:
    """Remove stage 16's merged literature files.

    They outrank stage 4's own copies for every reader, so a re-run stage 4
    must clear them or stages 5-15 read the previous run's set.
    """
    for name in TARGETED_MERGE_FILES:
        (run_dir / "stage-16" / name).unlink(missing_ok=True)


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    """Write a list of dicts as newline-delimited JSON."""
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _parse_jsonl_rows(text: str) -> list[dict[str, Any]]:
    """Parse newline-delimited JSON text into a list of dicts."""
    rows: list[dict[str, Any]] = []
    for line in text.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def _extract_code_block(content: str) -> str:
    """Extract code from a ```python ... ``` block."""
    if "```" not in content:
        return content.strip()
    # A closing fence has its line to itself; ``` inside a string does not. Every
    # language must match, or the end of a ```bash block is read as an opening fence.
    blocks = re.findall(
        r"^[ \t]*```([^\s`]*)[^\n`]*\n(.*?)^[ \t]*```[ \t]*$",
        content.replace("\r\n", "\n"),
        re.DOTALL | re.MULTILINE,
    )
    for _lang, code in sorted(blocks, key=lambda b: not b[0].lower().startswith(("py", "julia"))):
        if code.strip() and not re.search(r"```[ \t]*$", code, re.MULTILINE):
            return code.strip()
    parts = content.split("```")
    # Look for a block that starts with python (or is code-like)
    for i in range(1, len(parts), 2):
        block = parts[i]
        if block.startswith("python"):
            return block[len("python") :].strip()
        # Fallback: return first non-empty block
    for i in range(1, len(parts), 2):
        block = parts[i].strip()
        if block:
            return block
    return content.strip()


def _extract_multi_file_blocks(content: str, *, named_only: bool = False) -> dict[str, str]:
    """Parse LLM response containing multiple files with filename markers.

    Expected format::

        ```filename:main.py
        import model
        ...
        ```

        ```filename:model.py
        class MyModel:
        ...
        ```

    Also handles common LLM format variations:
    - ````` ```python filename:main.py````` (space before filename)
    - ````` ``` filename:main.py````` (space after backticks)
    - ``filename:main.py`` on next line after backticks
    - ``# FILE: main.py`` comment markers inside code blocks

    Falls back to treating the entire code block as ``main.py`` if no
    ``filename:`` markers are found, and makes the first file ``main.py`` if
    none has that name. *named_only* turns both off: a partial rewrite merged
    into an existing project must not overwrite ``main.py`` with a helper.

    Returns a dict mapping filename -> code content.
    """
    # R13-2: Multiple patterns to handle LLM format variations
    patterns = [
        # Original: ```filename:xxx.py or ```python filename:xxx.py
        re.compile(
            r"```(?:(?:python|julia)\s+)?filename:(\S+)\s*\n(.*?)```",
            flags=re.DOTALL,
        ),
        # Variation: ``` filename:xxx.py (space after backticks)
        re.compile(
            r"```\s+filename:(\S+)\s*\n(.*?)```",
            flags=re.DOTALL,
        ),
        # Variation: ```python\nfilename:xxx.py (filename on next line)
        re.compile(
            r"```(?:python|julia)?\s*\nfilename:(\S+)\s*\n(.*?)```",
            flags=re.DOTALL,
        ),
        # Variation: ```python\n# filename: xxx.py (comment marker)
        re.compile(
            r"```(?:python|julia)?\s*\n#\s*(?:FILE|filename)\s*:\s*(\S+\.(?:py|jl))\s*\n(.*?)```",
            flags=re.DOTALL,
        ),
    ]

    matches: list[tuple[str, str]] = []
    for pattern in patterns:
        matches = pattern.findall(content)
        # Prefer a closing fence at the start of a line: ``` inside the code is not
        # the end of the file. Fewer blocks that way means some closed mid-line.
        strict = re.compile(
            pattern.pattern.removesuffix("```") + r"^[ \t]*```", re.DOTALL | re.MULTILINE
        ).findall(content)
        if len(strict) >= len(matches):
            matches = strict
        if matches:
            break

    if matches:
        files: dict[str, str] = {}
        for fname, code in matches:
            fname = fname.strip()
            # Security: prevent path traversal
            if ".." in fname or fname.startswith("/"):
                continue
            # Normalise to flat filenames (strip leading ./ or subdirs for safety)
            fname = fname.replace("\\", "/").split("/")[-1]
            if fname.endswith(SOURCE_SUFFIXES):
                files[fname] = code.strip()
        if files:
            # Ensure there is a main.py entry point
            if not {"main.py", JULIA_MAIN} & files.keys() and not named_only:
                # Pick the first file as the entry point
                first_key = next(iter(files))
                files["main" + Path(first_key).suffix] = files.pop(first_key)
            return files

    if named_only:
        return {}

    # Fallback: single code block -> main.py
    code = _extract_code_block(content)
    if code.strip():
        return {"main.py": code}
    return {}


def _extract_rewrite(content: str) -> dict[str, str]:
    """Files of a partial LLM rewrite; an unnamed block is ``main.py``.

    A rewrite that names only a helper must not be taken for ``main.py``.
    """
    return _extract_multi_file_blocks(content, named_only=True) or _extract_multi_file_blocks(
        content
    )


def _run_crashed(run: dict[str, Any]) -> bool:
    """True if a stage 13 sandbox record ended in an error other than the time limit.

    What a crashed run printed first is not a result; a timeout's partial data is.
    """
    return bool(run.get("returncode")) and not run.get("timed_out")


def _extract_yaml_block(text: str) -> str:
    """Extract YAML content from a ```yaml ... ``` block, or return the whole text."""
    import re as _re

    match = _re.search(r"```(?:ya?ml)?\s*\n(.*?)\n```", text, _re.DOTALL)
    if match:
        return match.group(1).strip()
    # If no block found, assume entire text is YAML
    return text.strip()
