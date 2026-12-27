"""Lightweight in-memory sliding-window rate limiter (zero external dependencies)."""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque


class SlidingWindowRateLimiter:
    """Bounded in-memory rate limiter suitable for single-process local deployment."""

    def __init__(self, *, max_keys: int = 1024) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = defaultdict(deque)
        self._max_keys = max_keys

    def allow(self, key: str, *, limit: int, window_seconds: int = 60) -> tuple[bool, int]:
        """Record one attempt for ``key`` and return ``(allowed, remaining)``."""
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            if len(self._buckets) > self._max_keys:
                self._prune_locked(cutoff)
            dq = self._buckets[key]
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit:
                return False, 0
            dq.append(now)
            return True, limit - len(dq)

    def reset(self) -> None:
        """Clear all rate-limit state (used in tests)."""
        with self._lock:
            self._buckets.clear()

    def _prune_locked(self, cutoff: float) -> None:
        expired = [k for k, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
        for k in expired:
            del self._buckets[k]
        # Defensive cap if still oversized (evict oldest touched key).
        while len(self._buckets) > self._max_keys:
            oldest_key = next(iter(self._buckets))
            del self._buckets[oldest_key]


rate_limiter = SlidingWindowRateLimiter()
