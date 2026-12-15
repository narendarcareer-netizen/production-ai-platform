"""AI platform gateway: one front door for the portfolio's model services.

POST /v1/classify -> sentiment, POST /v1/chat -> LLM chat. Auth, rate
limiting, canary routing, circuit breakers, and metrics live here instead
of in each service. Backends default to in-process mocks; set
CLASSIFY_BACKEND_URL / CHAT_BACKEND_URL to proxy to real ones.
"""
from __future__ import annotations

import logging
import time
import uuid

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field, field_validator

from app import backends, metrics
from app.breaker import CircuitBreaker
from app.config import Settings
from app.ratelimit import RateLimiter
from app.router import pick_version

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("gateway")

SERVICE_VERSION = "1.0.0"
_started_at = time.time()

settings = Settings()
limiter = RateLimiter(settings.rate_limit_capacity, settings.rate_limit_refill_per_sec)
breakers = {
    "classify": CircuitBreaker(settings.breaker_failure_threshold, settings.breaker_reset_seconds),
    "chat": CircuitBreaker(settings.breaker_failure_threshold, settings.breaker_reset_seconds),
}

if not settings.auth_enabled:
    logger.warning("API_KEYS not set — auth DISABLED (local dev only). Set API_KEYS in production.")

app = FastAPI(
    title="production-ai-platform",
    description="AI platform gateway: auth, rate limiting, canary routing, circuit breakers, metrics",
    version=SERVICE_VERSION,
)


def _route_template(request: Request) -> str:
    """Route template for metric labels. Unknown paths collapse to
    'unmatched' so probes can't create a series per URL."""
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return path if path else "unmatched"


@app.middleware("http")
async def request_context(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
    request.state.request_id = request_id
    started = time.perf_counter()
    metrics.INFLIGHT_REQUESTS.inc()
    try:
        response = await call_next(request)
    except Exception:
        # Count the 500 before it propagates, or the duration histogram
        # only ever sees requests that succeeded and a crash loop looks
        # like a traffic drop instead of an error spike.
        metrics.HTTP_REQUEST_DURATION.labels(
            route=_route_template(request),
            method=request.method,
            status="500",
        ).observe(time.perf_counter() - started)
        logger.exception(
            "request_id=%s method=%s path=%s status=500 unhandled error",
            request_id, request.method, request.url.path,
        )
        raise
    finally:
        metrics.INFLIGHT_REQUESTS.dec()
    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    response.headers["X-Request-ID"] = request_id
    metrics.HTTP_REQUEST_DURATION.labels(
        route=_route_template(request),
        method=request.method,
        status=str(response.status_code),
    ).observe(time.perf_counter() - started)
    logger.info(
        "request_id=%s method=%s path=%s status=%s latency_ms=%s",
        request_id, request.method, request.url.path, response.status_code, latency_ms,
    )
    return response


def _authorize(route: str, api_key: str | None) -> str:
    if not settings.auth_enabled:
        return "anonymous"
    if api_key is None or api_key not in settings.api_keys:
        metrics.AUTH_REJECTED_TOTAL.labels(route=route).inc()
        raise HTTPException(status_code=401, detail="missing or invalid API key")
    return api_key


def _check_rate_limit(route: str, client_id: str) -> None:
    allowed, retry_after = limiter.allow(client_id)
    if not allowed:
        metrics.RATE_LIMITED_TOTAL.labels(route=route).inc()
        raise HTTPException(
            status_code=429,
            detail="rate limit exceeded",
            headers={"Retry-After": str(max(1, round(retry_after)))},
        )


def _guard(route: str, api_key: str | None) -> str:
    client_id = _authorize(route, api_key)
    _check_rate_limit(route, client_id)
    return client_id


class ClassifyRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)

    @field_validator("text")
    @classmethod
    def text_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("text must not be blank")
        return value


class ClassifyResponse(BaseModel):
    label: str
    confidence: float
    model_version: str
    served_by: str  # "mock" | "backend" | "fallback"
    latency_ms: float


class ChatMessage(BaseModel):
    role: str = Field(..., pattern="^(system|user|assistant)$")
    content: str = Field(..., min_length=1, max_length=4000)

    @field_validator("content")
    @classmethod
    def content_must_not_be_blank(cls, value: str) -> str:
        # min_length=1 lets "   " through; a whitespace-only turn is
        # just an empty message with extra steps.
        if not value.strip():
            raise ValueError("content must not be blank")
        return value


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(..., min_length=1, max_length=50)
    model: str = "mock-echo-v1"


class ChatResponse(BaseModel):
    reply: str
    model_version: str
    served_by: str
    latency_ms: float


@app.get("/")
def root():
    return {
        "service": "production-ai-platform",
        "version": SERVICE_VERSION,
        "endpoints": ["/health", "/ready", "/version", "/platform/status",
                      "/v1/models", "/v1/classify", "/v1/chat", "/metrics"],
    }


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready():
    """503 while any breaker is open, so Kubernetes sees the degradation
    instead of the gateway quietly serving fallbacks."""
    metrics.publish_breaker_states(breakers)
    open_backends = [n for n, b in breakers.items() if b.state.value == "open"]
    if open_backends:
        raise HTTPException(status_code=503, detail=f"circuit open: {open_backends}")
    return {"status": "ready"}


@app.get("/version")
def version():
    return {
        "service": "production-ai-platform",
        "service_version": SERVICE_VERSION,
        "uptime_seconds": round(time.time() - _started_at, 1),
    }


@app.get("/platform/status")
def platform_status():
    metrics.publish_breaker_states(breakers)
    return {
        "auth_enabled": settings.auth_enabled,
        "canary_weights": settings.canary_weights,
        "backends": {
            "classify": {
                "mode": "http" if settings.classify_backend_url else "mock",
                "url": settings.classify_backend_url or None,
                "breaker": breakers["classify"].snapshot(),
            },
            "chat": {
                "mode": "http" if settings.chat_backend_url else "mock",
                "url": settings.chat_backend_url or None,
                "breaker": breakers["chat"].snapshot(),
            },
        },
        "rate_limit": {
            "capacity": settings.rate_limit_capacity,
            "refill_per_sec": settings.rate_limit_refill_per_sec,
            "active_buckets": limiter.bucket_count(),
        },
    }


@app.get("/v1/models")
def list_models():
    total = sum(settings.canary_weights.values())
    return {
        "models": [
            {
                "version": version,
                "weight": weight,
                "traffic_share_pct": round(100 * weight / total, 1) if total else 0.0,
            }
            for version, weight in sorted(settings.canary_weights.items())
        ],
        "classify_backend": backends.MOCK_CLASSIFIER_VERSION
        if not settings.classify_backend_url else "http",
        "chat_backend": backends.MOCK_CHAT_VERSION
        if not settings.chat_backend_url else "http",
    }


@app.post("/v1/classify", response_model=ClassifyResponse)
async def classify(
    req: ClassifyRequest,
    request: Request,
    response: Response,
    x_api_key: str | None = Header(default=None),
):
    _guard("classify", x_api_key)
    version = pick_version(request.state.request_id, settings.canary_weights)
    started = time.perf_counter()
    breaker = breakers["classify"]
    served_by = "mock"
    try:
        if not breaker.allow():
            raise backends.BackendError("circuit breaker open")
        if settings.classify_backend_url:
            label, confidence, backend_version = await backends.http_classify(
                settings.classify_backend_url, req.text, settings.backend_timeout_seconds
            )
            model_version = f"{backend_version}+canary-{version}"
            served_by = "backend"
        else:
            label, confidence = backends.mock_classify(req.text)
            model_version = f"{backends.MOCK_CLASSIFIER_VERSION}+canary-{version}"
        breaker.record_success()
        status = "200"
    except backends.BackendError:
        breaker.record_failure()
        metrics.BACKEND_ERRORS_TOTAL.labels(backend="classify").inc()
        # Fallback share is the alertable signal; raw errors also count
        # breaker-open rejects that never reached a backend.
        metrics.FALLBACK_TOTAL.labels(backend="classify").inc()
        # Never fail the caller because a backend is down.
        label, confidence = backends.mock_classify(req.text)
        model_version = f"{backends.MOCK_CLASSIFIER_VERSION}+canary-{version}"
        served_by = "fallback"
        status = "200-fallback"
    latency = time.perf_counter() - started
    metrics.publish_breaker_states(breakers)
    metrics.REQUESTS_TOTAL.labels(route="classify", model_version=version, status=status).inc()
    metrics.REQUEST_LATENCY.labels(route="classify", model_version=version).observe(latency)
    # Provenance in headers too — access logs capture headers far more
    # often than bodies.
    response.headers["X-Model-Version"] = model_version
    response.headers["X-Served-By"] = served_by
    return ClassifyResponse(
        label=label,
        confidence=round(confidence, 4),
        model_version=model_version,
        served_by=served_by,
        latency_ms=round(latency * 1000, 2),
    )


@app.post("/v1/chat", response_model=ChatResponse)
async def chat(
    req: ChatRequest,
    request: Request,
    response: Response,
    x_api_key: str | None = Header(default=None),
):
    _guard("chat", x_api_key)
    version = pick_version(request.state.request_id, settings.canary_weights)
    started = time.perf_counter()
    breaker = breakers["chat"]
    messages = [m.model_dump() for m in req.messages]
    served_by = "mock"
    try:
        if not breaker.allow():
            raise backends.BackendError("circuit breaker open")
        if settings.chat_backend_url:
            reply = await backends.http_chat(
                settings.chat_backend_url, messages, req.model,
                settings.backend_timeout_seconds,
            )
            model_version = f"{req.model}+canary-{version}"
            served_by = "backend"
        else:
            reply = backends.mock_chat(messages)
            model_version = f"{backends.MOCK_CHAT_VERSION}+canary-{version}"
        breaker.record_success()
        status = "200"
    except backends.BackendError:
        breaker.record_failure()
        metrics.BACKEND_ERRORS_TOTAL.labels(backend="chat").inc()
        metrics.FALLBACK_TOTAL.labels(backend="chat").inc()
        reply = backends.mock_chat(messages)
        model_version = f"{backends.MOCK_CHAT_VERSION}+canary-{version}"
        served_by = "fallback"
        status = "200-fallback"
    latency = time.perf_counter() - started
    metrics.publish_breaker_states(breakers)
    metrics.REQUESTS_TOTAL.labels(route="chat", model_version=version, status=status).inc()
    metrics.REQUEST_LATENCY.labels(route="chat", model_version=version).observe(latency)
    response.headers["X-Model-Version"] = model_version
    response.headers["X-Served-By"] = served_by
    return ChatResponse(
        reply=reply,
        model_version=model_version,
        served_by=served_by,
        latency_ms=round(latency * 1000, 2),
    )


@app.get("/metrics")
def metrics_endpoint():
    metrics.publish_breaker_states(breakers)
    metrics.RATE_LIMITER_BUCKETS.set(limiter.bucket_count())
    return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)
