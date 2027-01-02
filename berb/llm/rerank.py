"""Order documents by relevance to a query with OpenRouter's rerank endpoint."""

from __future__ import annotations

import json
import logging
import urllib.request
from typing import TYPE_CHECKING, Any

from berb.llm.registry import RERANK_MODEL

if TYPE_CHECKING:
    from berb.llm.client import LLMConfig

logger = logging.getLogger(__name__)


def on_openrouter(config: LLMConfig) -> bool:
    """Whether *config* talks to OpenRouter, the only service with these endpoints."""
    return "openrouter.ai" in str(getattr(config, "base_url", ""))


def post(config: LLMConfig, endpoint: str, body: dict[str, Any]) -> dict[str, Any]:
    """Send *body* to an OpenRouter endpoint that the chat client does not know."""
    request = urllib.request.Request(
        f"{config.base_url.rstrip('/')}/{endpoint}",
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
            "User-Agent": config.user_agent,
        },
    )
    with urllib.request.urlopen(request, timeout=config.timeout_sec) as resp:
        answer: dict[str, Any] = json.loads(resp.read())
    return answer


def rerank(config: LLMConfig, query: str, documents: list[str]) -> list[int]:
    """Return the indices of *documents*, most relevant first.

    Only OpenRouter serves this endpoint; the caller checks ``config.base_url``.
    Raises on any network or API error, so the caller can keep its own order.
    """
    from berb.llm.cost_tracker import current_attribution, get_cost_tracker

    with get_cost_tracker().reserve(0.01):
        data = post(
            config, "rerank", {"model": RERANK_MODEL, "query": query, "documents": documents}
        )
    order = [int(r["index"]) for r in data["results"]]
    if sorted(order) != list(range(len(documents))):
        raise ValueError(f"rerank returned {len(order)} results for {len(documents)} documents")

    from berb.llm.client import _usage_cost

    usage = data.get("usage") or {}
    stage, phase = current_attribution()
    get_cost_tracker().record_from_llm_response(
        RERANK_MODEL,
        int(usage.get("total_tokens") or 0),
        0,
        stage=stage,
        phase=phase,
        reported_cost=_usage_cost(usage),
    )
    return order


def try_rerank(config: LLMConfig | None, query: str, documents: list[str]) -> list[int] | None:
    """:func:`rerank`, or None when OpenRouter is not in use or the call fails."""
    if config is None or not documents or not on_openrouter(config):
        return None
    try:
        return rerank(config, query, documents)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Rerank failed, keeping the given order: %s", exc)
        return None
