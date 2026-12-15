"""Gateway configuration, all from environment variables.

Every knob has a safe local-dev default so `uvicorn app.main:app` works
with zero setup. In Kubernetes these come from the ConfigMap/Secret in
k8s/ — see README "Configuration".
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _parse_keys(raw: str) -> frozenset[str]:
    return frozenset(k.strip() for k in raw.split(",") if k.strip())


def _parse_float(name: str, default: float, minimum: float) -> float:
    """Read a float env var, falling back to `default` on junk or
    out-of-range values.

    A typo in a ConfigMap (RATE_LIMIT_CAPACITY=abc) must not crash the
    gateway at import time — it should start with the safe default and
    let the operator notice the misconfiguration from behaviour, not
    from a CrashLoopBackOff.
    """
    raw = os.environ.get(name, "")
    if not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def _parse_int(name: str, default: int, minimum: int) -> int:
    """Integer twin of _parse_float (same fallback contract)."""
    raw = os.environ.get(name, "")
    if not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def _parse_weights(raw: str, default: dict[str, int]) -> dict[str, int]:
    """Parse 'v1=90,v2=10' into {'v1': 90, 'v2': 10}. Falls back on junk."""
    if not raw.strip():
        return dict(default)
    out: dict[str, int] = {}
    for part in raw.split(","):
        if "=" not in part:
            return dict(default)
        name, _, value = part.partition("=")
        try:
            out[name.strip()] = int(value.strip())
        except ValueError:
            return dict(default)
    if not out or any(v < 0 for v in out.values()) or sum(out.values()) == 0:
        return dict(default)
    return out


@dataclass
class Settings:
    # Comma-separated API keys. Empty = auth disabled (local dev only —
    # the gateway logs a loud warning at startup in that mode).
    api_keys: frozenset[str] = field(
        default_factory=lambda: _parse_keys(os.environ.get("API_KEYS", ""))
    )
    # Token bucket per API key: burst capacity + refill rate (tokens/sec).
    rate_limit_capacity: float = field(
        default_factory=lambda: _parse_float("RATE_LIMIT_CAPACITY", 20.0, minimum=1.0)
    )
    rate_limit_refill_per_sec: float = field(
        default_factory=lambda: _parse_float("RATE_LIMIT_REFILL_PER_SEC", 5.0, minimum=0.0)
    )
    # Canary weights per model version, e.g. CANARY_WEIGHTS="v1=90,v2=10".
    canary_weights: dict[str, int] = field(
        default_factory=lambda: _parse_weights(
            os.environ.get("CANARY_WEIGHTS", ""), {"v1": 90, "v2": 10}
        )
    )
    # Optional real backends. Empty = in-process mock (dev/CI/demo).
    classify_backend_url: str = os.environ.get("CLASSIFY_BACKEND_URL", "").rstrip("/")
    chat_backend_url: str = os.environ.get("CHAT_BACKEND_URL", "").rstrip("/")
    backend_timeout_seconds: float = field(
        default_factory=lambda: _parse_float("BACKEND_TIMEOUT_SECONDS", 5.0, minimum=0.1)
    )
    # Circuit breaker: open after N consecutive failures, retry after S sec.
    breaker_failure_threshold: int = field(
        default_factory=lambda: _parse_int("BREAKER_FAILURE_THRESHOLD", 3, minimum=1)
    )
    breaker_reset_seconds: float = field(
        default_factory=lambda: _parse_float("BREAKER_RESET_SECONDS", 30.0, minimum=0.0)
    )

    @property
    def auth_enabled(self) -> bool:
        return len(self.api_keys) > 0
