"""Prometheus metrics for the gateway.

Labels are deliberately low-cardinality (route, model version, status
class) — never API keys or request ids, which would explode the series
count. Per-version latency/error splits are what make canary rollouts
safe to judge.
"""
from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

REQUESTS_TOTAL = Counter(
    "gateway_requests_total",
    "Gateway requests by route, model version, and status",
    ["route", "model_version", "status"],
)
REQUEST_LATENCY = Histogram(
    "gateway_request_latency_seconds",
    "End-to-end gateway latency by route and model version",
    ["route", "model_version"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
RATE_LIMITED_TOTAL = Counter(
    "gateway_rate_limited_total",
    "Requests rejected by the rate limiter, by route",
    ["route"],
)
AUTH_REJECTED_TOTAL = Counter(
    "gateway_auth_rejected_total",
    "Requests rejected for missing/invalid API keys, by route",
    ["route"],
)
BACKEND_ERRORS_TOTAL = Counter(
    "gateway_backend_errors_total",
    "Backend failures (incl. circuit-breaker fallbacks), by backend",
    ["backend"],
)
FALLBACK_TOTAL = Counter(
    "gateway_fallback_total",
    "Responses served by the mock fallback after a backend failure, by backend",
    ["backend"],
)
BREAKER_STATE = Gauge(
    "gateway_circuit_breaker_state",
    "Circuit breaker state per backend: 0=closed, 1=half_open, 2=open",
    ["backend"],
)
INFLIGHT_REQUESTS = Gauge(
    "gateway_inflight_requests",
    "Requests currently being served by the gateway",
)
RATE_LIMITER_BUCKETS = Gauge(
    "gateway_rate_limiter_buckets",
    "API keys with an active rate-limit bucket",
)
HTTP_REQUEST_DURATION = Histogram(
    "gateway_http_request_duration_seconds",
    "HTTP request latency by route template (unmatched paths collapse "
    "to 'unmatched' so unknown URLs cannot explode series count)",
    ["route", "method", "status"],
    buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

_STATE_VALUE = {"closed": 0, "half_open": 1, "open": 2}


def publish_breaker_states(breakers: dict) -> None:
    for name, breaker in breakers.items():
        BREAKER_STATE.labels(backend=name).set(_STATE_VALUE[breaker.state.value])
