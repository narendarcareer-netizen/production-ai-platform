"""Per-API-key token-bucket rate limiter.

In-memory and per-replica on purpose — it shows the mechanism (burst +
refill + Retry-After) without pretending to be distributed. For real
multi-replica limiting this moves to Redis or the ingress controller;
`allow(key) -> (ok, retry_after)` is the seam.
"""
from __future__ import annotations

import time


class TokenBucket:
    def __init__(self, capacity: float, refill_per_sec: float) -> None:
        self.capacity = capacity
        self.refill_per_sec = refill_per_sec
        self._tokens = capacity
        self._updated = time.monotonic()

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self._updated
        self._updated = now
        self._tokens = min(self.capacity, self._tokens + elapsed * self.refill_per_sec)

    def try_consume(self) -> tuple[bool, float]:
        """Take one token. Returns (allowed, seconds_until_next_token)."""
        self._refill()
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return True, 0.0
        if self.refill_per_sec <= 0:
            return False, 60.0
        return False, (1.0 - self._tokens) / self.refill_per_sec


class RateLimiter:
    """One bucket per API key (or per client id when auth is off)."""

    def __init__(self, capacity: float, refill_per_sec: float) -> None:
        self.capacity = capacity
        self.refill_per_sec = refill_per_sec
        self._buckets: dict[str, TokenBucket] = {}

    def allow(self, key: str) -> tuple[bool, float]:
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = TokenBucket(self.capacity, self.refill_per_sec)
            self._buckets[key] = bucket
        return bucket.try_consume()

    def bucket_count(self) -> int:
        return len(self._buckets)
