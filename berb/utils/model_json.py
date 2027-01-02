"""Ask a model for JSON and read the reply without trusting it.

Every reader is total: a reply of the wrong shape gives an empty value, never an error.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

from berb.utils.json_parse import parse_json_object

logger = logging.getLogger(__name__)


def ask_json(ask: Callable[[str], str], prompt: str) -> dict[str, Any]:
    """The model's JSON object, or an empty one if the call or the reply failed.

    A refusal at the spending limit is raised: it is no answer to the question.
    """
    # At call time: berb.llm is slow to import and not needed to read a reply.
    from berb.llm.cost_tracker import SpendingLimitReachedError

    try:
        payload = parse_json_object(ask(prompt))
    except SpendingLimitReachedError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("Model call for JSON failed: %s", exc)
        return {}
    if payload is None:
        logger.warning("The model's reply was not a JSON object")
    return payload or {}


def read_number(value: object, top: int) -> int:
    """*value* as a number from 1 to *top*, else 0."""
    text = str(value)
    return int(text) if text.isdecimal() and 0 < int(text) <= top else 0


def read_entries(payload: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    """The objects in the list under *key*."""
    found = payload.get(key)
    return [e for e in found if isinstance(e, dict)] if isinstance(found, list) else []


def read_strings(value: object) -> tuple[str, ...]:
    """The non-empty strings of a list, without surrounding space."""
    if not isinstance(value, list):
        return ()
    return tuple(v.strip() for v in value if isinstance(v, str) and v.strip())
