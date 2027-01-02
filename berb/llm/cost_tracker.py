"""Per-run cost and token accounting for Berb.

Thread-safe, process-safe accumulator that attributes LLM cost per run,
per stage, per phase, and per node. Populated at the single lowest choke
point in LLMClient where every provider response is normalized.

Usage:
    tracker = CostTracker()
    tracker.record(CostEvent(
        stage=12,
        phase="baseline",
        node_id="abc-123",
        model="openai/gpt-4o-mini",
        provider="openai",
        prompt_tokens=500,
        completion_tokens=200,
        cost_usd=0.0015,
        purpose="codegen",
    ))
    print(tracker.total_usd())
    print(tracker.by_stage())
"""

from __future__ import annotations

import contextvars
import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .pricing import PricingTable

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Ambient stage attribution (A4-3)
# ─────────────────────────────────────────────────────────────────────────────
#
# CostEvent has stage/phase fields and by_stage()/by_phase() aggregators, but
# the recording choke point (LLMClient._record_llm_cost) sits many frames below
# the runner and has no access to which stage it is serving — so every
# aggregator returned {}. Threading stage/phase through every LLM call
# signature would touch far more code than the problem warrants.
#
# ContextVars are the right tool here specifically because DAG-level stages run
# concurrently via asyncio.gather(): each asyncio task gets its own context, so
# concurrent stages cannot cross-attribute each other's cost the way a plain
# module global would. asyncio.to_thread() copies the context too, so
# sync stage bodies dispatched to worker threads inherit the correct stage.

_current_stage: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "berb_cost_current_stage", default=None
)
_current_phase: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "berb_cost_current_phase", default=None
)


@contextmanager
def stage_attribution(stage: int | None, phase: str | None = None) -> Iterator[None]:
    """Attribute every LLM cost recorded inside this block to *stage*/*phase*."""
    stage_token = _current_stage.set(stage)
    phase_token = _current_phase.set(phase)
    try:
        yield
    finally:
        _current_stage.reset(stage_token)
        _current_phase.reset(phase_token)


def current_attribution() -> tuple[int | None, str | None]:
    """Return the ambient ``(stage, phase)`` for cost attribution."""
    return _current_stage.get(), _current_phase.get()


_current_node: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "berb_cost_current_node", default=None
)


@contextmanager
def node_attribution(node_id: str) -> Iterator[None]:
    """Attribute every LLM cost recorded inside this block to search node *node_id*.

    Search nodes expand concurrently under asyncio.gather, so a before/after
    delta of the global total would charge each node for its siblings' calls.
    """
    token = _current_node.set(node_id)
    try:
        yield
    finally:
        _current_node.reset(token)


def current_node() -> str | None:
    """Return the ambient search node id for cost attribution."""
    return _current_node.get()


class SpendingLimitReachedError(RuntimeError):
    """The next call could take this run past its spending limit, so it was not sent."""


# Held back for a call whose price is unknown.
_UNKNOWN_CALL_USD = 0.25


@dataclass(frozen=True)
class CostEvent:
    """A single cost-tracking event.

    Attributes:
        timestamp: When the event occurred
        stage: Pipeline stage (None if not stage-attributable)
        phase: Research phase ("baseline", "tuning", "creative", "ablation")
        node_id: Journal node ID this cost is attributed to
        model: Full model identifier (e.g. "openai/gpt-4o-mini")
        provider: Provider name (e.g. "openai", "anthropic")
        prompt_tokens: Input token count
        completion_tokens: Output token count
        cost_usd: Calculated cost in USD
        purpose: Purpose category ("codegen", "feedback", "vlm", "review", "writeup", "other")
    """

    timestamp: datetime
    stage: int | None = None
    phase: str | None = None
    node_id: str | None = None
    model: str = "unknown"
    provider: str = "unknown"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    purpose: str = "other"


class CostTracker:
    """Thread-safe, process-safe accumulator for per-run LLM cost accounting.

    Thread-safety is provided by a reentrant lock. Process-safety is NOT
    provided by default — use a shared file or database for multi-process
    scenarios (future work).

    Populated at the lowest choke point in LLMClient so every provider
    response is captured exactly once.
    """

    def __init__(self, pricing_path: Path | str | None = None) -> None:
        """Initialize cost tracker.

        Args:
            pricing_path: Optional path to pricing.yaml. Uses built-in
                pricing table if None.
        """
        self._lock = threading.RLock()
        self._released = threading.Condition(self._lock)
        self._events: list[CostEvent] = []
        self._pricing = PricingTable(pricing_path)
        self._closed = False
        # model -> calls that had neither a pricing entry nor a provider-reported cost
        self._unpriced: dict[str, int] = {}
        self._limit_usd = 0.0  # 0 = no limit
        self._earlier_usd = 0.0
        self._reserved_usd = 0.0
        self._refused = False

    # ─────────────────────────────────────────────────────────────────────────
    # Spending limit
    # ─────────────────────────────────────────────────────────────────────────

    def set_limit(self, limit_usd: float, earlier_usd: float = 0.0) -> None:
        """Allow at most *limit_usd*, of which *earlier_usd* is already spent. 0 = no limit."""
        with self._lock:
            self._limit_usd = max(0.0, limit_usd)
            self._earlier_usd = max(0.0, earlier_usd)
            self._refused = False

    @property
    def refused(self) -> bool:
        """Whether a call was refused because of the limit."""
        with self._lock:
            return self._refused

    @property
    def limit_reached(self) -> bool:
        """Whether a call was refused or the limit is spent; no further call will be sent."""
        with self._lock:
            return self._limit_usd > 0 and (
                self._refused or self._earlier_usd + self.total_usd() >= self._limit_usd
            )

    def can_afford(self, most_usd: float, keep_usd: float = 0.0) -> bool:
        """Whether *most_usd* fits and leaves *keep_usd* for later; ask before an optional step.

        Unlike :meth:`reserve`, a "no" refuses nothing: later calls still go through.
        """
        with self._lock:
            if self._limit_usd <= 0:
                return True
            left = self._limit_usd - self._earlier_usd - self.total_usd() - self._reserved_usd
            return not self._refused and most_usd + keep_usd <= left

    @contextmanager
    def reserve(self, most_usd: float) -> Iterator[None]:
        """Hold back what a call may cost at most; refuse the call if that is too much.

        If it would fit but for the calls under way, it waits for those to end, because
        most cost far less than they could.

        After one refusal every later call is refused too: a stage that swallowed the
        error would otherwise go on with half of its answers missing.
        """
        with self._lock:
            while self._limit_usd > 0:
                left = self._limit_usd - self._earlier_usd - self.total_usd()
                if self._refused or most_usd > left:
                    self._refused = True
                    self._released.notify_all()
                    raise SpendingLimitReachedError(
                        f"Spending limit of ${self._limit_usd:.2f}: ${left:.2f} is left, "
                        f"and the next call could cost up to ${most_usd:.2f}"
                    )
                if self._reserved_usd + most_usd <= left:
                    break
                self._released.wait()
            self._reserved_usd += most_usd
        try:
            yield
        finally:
            with self._lock:
                self._reserved_usd -= most_usd
                self._released.notify_all()

    def most_usd(self, model: str, prompt_chars: int, max_tokens: int) -> float:
        """The most a call can cost: a token for every 2 characters, and the longest answer."""
        from .openrouter_models_data import OPENROUTER_MODELS

        prompt_tokens = prompt_chars // 2
        listed = OPENROUTER_MODELS.get(model)
        if listed is not None:
            return (
                prompt_tokens * listed.input_price + max_tokens * listed.output_price
            ) / 1_000_000
        cost = self._pricing.compute_cost(model, prompt_tokens, max_tokens)
        return _UNKNOWN_CALL_USD if cost is None else cost

    # ─────────────────────────────────────────────────────────────────────────
    # Recording
    # ─────────────────────────────────────────────────────────────────────────

    def record(self, event: CostEvent) -> None:
        """Record a cost event.

        Thread-safe.

        Args:
            event: The cost event to record.
        """
        with self._lock:
            if self._closed:
                logger.warning("Attempted to record cost event on closed tracker")
                return
            self._events.append(event)

    def record_from_llm_response(
        self,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        *,
        stage: int | None = None,
        phase: str | None = None,
        node_id: str | None = None,
        purpose: str = "other",
        reported_cost: float | None = None,
    ) -> CostEvent:
        """Convenience: build and record a CostEvent from LLM usage stats.

        A provider-reported cost above 0 wins: it is exact and reflects cache
        discounts, while the pricing table is list price and may be a loose
        suffix match. Otherwise the cost comes from the pricing table. With
        neither, the call is recorded at $0.0, warned about once per model,
        and listed under ``unpriced_models`` in the report, so a $0 here
        reads as "unknown", not "free".

        Args:
            model: Full model identifier
            prompt_tokens: Input token count
            completion_tokens: Output token count
            stage: Optional pipeline stage
            phase: Optional research phase
            node_id: Optional journal node ID
            purpose: Purpose category
            reported_cost: Cost the provider returned for this call, if any.

        Returns:
            The recorded CostEvent.
        """
        if reported_cost is not None and reported_cost > 0:
            cost_usd: float | None = float(reported_cost)
        else:
            cost_usd = self._pricing.compute_cost(model, prompt_tokens, completion_tokens)

        if cost_usd is None:
            with self._lock:
                first = model not in self._unpriced
                self._unpriced[model] = self._unpriced.get(model, 0) + 1
            if first:
                logger.warning(
                    "pricing_unknown: model=%r has no pricing entry and the provider "
                    "reported no cost; recorded as $0.0, so spend is understated",
                    model,
                )
            cost_usd = 0.0

        event = CostEvent(
            timestamp=datetime.now(UTC),
            stage=stage,
            phase=phase,
            node_id=node_id,
            model=model,
            provider=model.split("/")[0] if "/" in model else "unknown",
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost_usd,
            purpose=purpose,
        )
        self.record(event)
        return event

    # ─────────────────────────────────────────────────────────────────────────
    # Aggregation
    # ─────────────────────────────────────────────────────────────────────────

    def total_usd(self) -> float:
        """Total cost across all events."""
        with self._lock:
            return sum(e.cost_usd for e in self._events)

    def total_tokens(self) -> int:
        """Total tokens across all events."""
        with self._lock:
            return sum(e.prompt_tokens + e.completion_tokens for e in self._events)

    def node_usd(self, node_id: str) -> float:
        """Cost attributed to one search node."""
        with self._lock:
            return sum(e.cost_usd for e in self._events if e.node_id == node_id)

    def by_stage(self) -> dict[int, float]:
        """Cost breakdown by pipeline stage."""
        with self._lock:
            result: dict[int, float] = {}
            for e in self._events:
                if e.stage is not None:
                    result[e.stage] = result.get(e.stage, 0.0) + e.cost_usd
            return result

    def by_purpose(self) -> dict[str, float]:
        """Cost breakdown by purpose category."""
        with self._lock:
            result: dict[str, float] = {}
            for e in self._events:
                result[e.purpose] = result.get(e.purpose, 0.0) + e.cost_usd
            return result

    def by_phase(self) -> dict[str, float]:
        """Cost breakdown by research phase."""
        with self._lock:
            result: dict[str, float] = {}
            for e in self._events:
                if e.phase is not None:
                    result[e.phase] = result.get(e.phase, 0.0) + e.cost_usd
            return result

    def by_node(self) -> dict[str, float]:
        """Cost breakdown by journal node."""
        with self._lock:
            result: dict[str, float] = {}
            for e in self._events:
                if e.node_id is not None:
                    result[e.node_id] = result.get(e.node_id, 0.0) + e.cost_usd
            return result

    def events_by_stage(self, stage: int) -> list[CostEvent]:
        """All events for a given stage."""
        with self._lock:
            return [e for e in self._events if e.stage == stage]

    # ─────────────────────────────────────────────────────────────────────────
    # Reporting
    # ─────────────────────────────────────────────────────────────────────────

    def to_report(self) -> dict[str, Any]:
        """Serialize all cost data to a dictionary for cost_report.json."""
        with self._lock:
            return {
                "total_cost_usd": round(self.total_usd(), 6),
                "earlier_cost_usd": round(self._earlier_usd, 6),
                "limit_usd": self._limit_usd,
                "total_tokens": self.total_tokens(),
                "by_stage": {str(k): round(v, 6) for k, v in self.by_stage().items()},
                "by_purpose": {k: round(v, 6) for k, v in self.by_purpose().items()},
                "by_phase": {k: round(v, 6) for k, v in self.by_phase().items()},
                "num_events": len(self._events),
                "pricing_version": self._pricing.version,
                "unpriced_models": dict(self._unpriced),
            }

    def reset(self) -> None:
        """Clear all recorded events."""
        with self._lock:
            self._events.clear()
            self._unpriced.clear()
            self._refused = False

    def close(self) -> dict[str, Any]:
        """Close the tracker and return the final report.

        After close(), further record() calls are silently dropped.

        Returns:
            The final cost report dictionary.
        """
        with self._lock:
            self._closed = True
            return self.to_report()

    def __enter__(self) -> CostTracker:
        """Context manager support."""
        return self

    def __exit__(self, *args: Any) -> None:
        """Close on context exit."""
        self.close()


# Module-level global tracker
_tracker: CostTracker | None = None
_tracker_lock = threading.RLock()


def get_cost_tracker(pricing_path: Path | str | None = None) -> CostTracker:
    """Get or create the module-level singleton cost tracker.

    Args:
        pricing_path: Optional path to pricing.yaml.

    Returns:
        A shared CostTracker instance.
    """
    global _tracker
    with _tracker_lock:
        if _tracker is None or _tracker._closed:  # noqa: SLF001
            _tracker = CostTracker(pricing_path=pricing_path)
        return _tracker
