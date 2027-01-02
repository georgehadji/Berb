"""Circuit breaker shared by the literature and search clients.

After ``threshold`` rate-limit failures in a row it refuses requests for a
cooldown, then lets one probe through. A failed probe doubles the cooldown.
"""

from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger(__name__)

CLOSED = "closed"
OPEN = "open"
HALF_OPEN = "half_open"


class RateLimitBreaker:
    """Three-state breaker for one external service. Thread-safe."""

    def __init__(
        self,
        service: str,
        *,
        threshold: int = 3,
        initial_cooldown_sec: float = 120,
        max_cooldown_sec: float = 600,
    ) -> None:
        self.service = service
        self.threshold = threshold
        self.initial_cooldown_sec = initial_cooldown_sec
        self.max_cooldown_sec = max_cooldown_sec
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        """Back to the initial state (for tests)."""
        with self._lock:
            self.state = CLOSED
            self.failures = 0
            self.cooldown_sec = self.initial_cooldown_sec
            self.open_since = 0.0
            self.trip_count = 0

    def allows_request(self) -> bool:
        """Whether a request may go out now."""
        with self._lock:
            if self.state != OPEN:
                return True
            elapsed = time.monotonic() - self.open_since
            if elapsed < self.cooldown_sec:
                return False
            self.state = HALF_OPEN
            logger.info("%s circuit breaker: trying one request after %.0fs", self.service, elapsed)
            return True

    def record_success(self) -> None:
        """Record a successful request."""
        with self._lock:
            self.failures = 0
            if self.state != CLOSED:
                logger.info("%s circuit breaker closed (request succeeded)", self.service)
                self.state = CLOSED
                self.cooldown_sec = self.initial_cooldown_sec

    def record_failure(self) -> bool:
        """Record a rate-limit failure. Returns True if the breaker is now open."""
        with self._lock:
            self.failures += 1
            if self.state == HALF_OPEN:
                self.cooldown_sec = min(self.cooldown_sec * 2, self.max_cooldown_sec)
            elif self.failures < self.threshold:
                return False
            self.state = OPEN
            self.open_since = time.monotonic()
            self.trip_count += 1
            logger.warning(
                "%s circuit breaker open after %d failures in a row: cooldown %.0fs (trip #%d)",
                self.service,
                self.failures,
                self.cooldown_sec,
                self.trip_count,
            )
            return True
