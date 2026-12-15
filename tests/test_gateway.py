"""Integration tests through the FastAPI gateway (mock backends)."""
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)
KEY = {"X-API-Key": "key-a"}
KEY_B = {"X-API-Key": "key-b"}


def test_health_and_version():
    assert client.get("/health").json() == {"status": "ok"}
    body = client.get("/version").json()
    assert body["service"] == "production-ai-platform"
    assert body["uptime_seconds"] >= 0


def test_ready_when_breakers_closed():
    assert client.get("/ready").status_code == 200


def test_classify_happy_path():
    resp = client.post("/v1/classify", json={"text": "I love this, it is great"}, headers=KEY)
    assert resp.status_code == 200
    body = resp.json()
    assert body["label"] == "positive"
    assert body["served_by"] == "mock"
    assert "canary-" in body["model_version"]
    assert resp.headers["X-Request-ID"]  # request id echoed/generated


def test_classify_rejects_blank_text():
    resp = client.post("/v1/classify", json={"text": "   "}, headers=KEY)
    assert resp.status_code == 422


def test_auth_required():
    assert client.post("/v1/classify", json={"text": "hi"}).status_code == 401
    bad = client.post(
        "/v1/classify", json={"text": "hi"}, headers={"X-API-Key": "wrong"}
    )
    assert bad.status_code == 401


def test_chat_happy_path():
    resp = client.post(
        "/v1/chat",
        json={"messages": [{"role": "user", "content": "hello platform"}]},
        headers=KEY_B,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "hello platform" in body["reply"]
    assert body["served_by"] == "mock"


def test_rate_limit_returns_429_with_retry_after():
    headers = {"X-API-Key": "key-ratelimit"}  # dedicated key, capacity 5
    statuses = [
        client.post("/v1/classify", json={"text": "great"}, headers=headers).status_code
        for _ in range(8)
    ]
    assert statuses[:5] == [200] * 5
    assert 429 in statuses[5:]
    limited = client.post("/v1/classify", json={"text": "great"}, headers=headers)
    if limited.status_code == 429:
        assert int(limited.headers["Retry-After"]) >= 1


def test_list_models_reports_canary_shares():
    body = client.get("/v1/models").json()
    by_version = {m["version"]: m for m in body["models"]}
    assert by_version["v1"]["weight"] == 90
    assert by_version["v1"]["traffic_share_pct"] == 90.0
    assert by_version["v2"]["traffic_share_pct"] == 10.0
    assert sum(m["traffic_share_pct"] for m in body["models"]) == 100.0
    assert body["classify_backend"] == "mock-lexicon-v1"
    assert body["chat_backend"] == "mock-echo-v1"


def test_platform_status_shape():
    body = client.get("/platform/status").json()
    assert body["auth_enabled"] is True
    assert body["canary_weights"] == {"v1": 90, "v2": 10}
    assert body["backends"]["classify"]["mode"] == "mock"
    assert body["backends"]["classify"]["breaker"]["state"] == "closed"


def test_metrics_exposed():
    client.post("/v1/classify", json={"text": "great"}, headers=KEY)
    text = client.get("/metrics").text
    assert "gateway_requests_total" in text
    assert "gateway_circuit_breaker_state" in text


def test_rate_limiter_buckets_gauge_and_status():
    # KEY_B: key-a's capacity-5 bucket is shared across this module's
    # tests and the canary-stability test needs its tokens.
    client.post("/v1/classify", json={"text": "great"}, headers=KEY_B)
    text = client.get("/metrics").text
    assert "gateway_rate_limiter_buckets" in text
    body = client.get("/platform/status").json()
    assert body["rate_limit"]["active_buckets"] >= 1


def test_inflight_gauge_returns_to_zero():
    from app import metrics

    client.post("/v1/classify", json={"text": "great"}, headers=KEY)
    text = client.get("/metrics").text
    assert "gateway_inflight_requests" in text
    # The scrape itself is the only in-flight request, so the gauge
    # reads 1.0 in the exposition...
    for line in text.splitlines():
        if line.startswith("gateway_inflight_requests "):
            assert float(line.split()[1]) == 1.0
    # ...and drops back to zero once the scrape completes.
    assert metrics.INFLIGHT_REQUESTS._value.get() == 0.0


def test_canary_version_stable_for_same_request_id():
    headers = {**KEY, "X-Request-ID": "stable-request-id-1"}
    first = client.post("/v1/classify", json={"text": "great"}, headers=headers).json()
    second = client.post("/v1/classify", json={"text": "great"}, headers=headers).json()
    assert first["model_version"] == second["model_version"]


def test_model_version_response_header():
    headers = {"X-API-Key": "key-headers"}  # dedicated key: fresh rate-limit bucket
    classify = client.post("/v1/classify", json={"text": "great"}, headers=headers)
    assert classify.status_code == 200
    assert classify.headers["X-Model-Version"] == classify.json()["model_version"]
    chat = client.post(
        "/v1/chat",
        json={"messages": [{"role": "user", "content": "hi"}]},
        headers=headers,
    )
    assert chat.status_code == 200
    assert chat.headers["X-Model-Version"] == chat.json()["model_version"]


def test_served_by_response_header():
    headers = {"X-API-Key": "key-headers"}  # dedicated key: fresh rate-limit bucket
    classify = client.post("/v1/classify", json={"text": "great"}, headers=headers)
    assert classify.status_code == 200
    assert classify.headers["X-Served-By"] == classify.json()["served_by"] == "mock"
    chat = client.post(
        "/v1/chat",
        json={"messages": [{"role": "user", "content": "hi"}]},
        headers=headers,
    )
    assert chat.status_code == 200
    assert chat.headers["X-Served-By"] == chat.json()["served_by"] == "mock"


def test_fallback_counter_and_header_when_breaker_open():
    from app.main import breakers

    def fallback_count() -> float:
        for line in client.get("/metrics").text.splitlines():
            if line.startswith('gateway_fallback_total{backend="classify"}'):
                return float(line.rsplit(" ", 1)[1])
        return 0.0

    before = fallback_count()
    breaker = breakers["classify"]
    try:
        for _ in range(breaker.failure_threshold):
            breaker.record_failure()
        assert breaker.state.value == "open"
        resp = client.post(
            "/v1/classify", json={"text": "great"}, headers={"X-API-Key": "key-b"}
        )
        assert resp.status_code == 200  # fallback serves, caller never fails
        assert resp.json()["served_by"] == "fallback"
        assert resp.headers["X-Served-By"] == "fallback"
        assert fallback_count() == before + 1
    finally:
        breaker.record_success()  # restore closed state for other tests
    assert breaker.state.value == "closed"


def test_http_duration_histogram_by_route_template():
    client.post("/v1/classify", json={"text": "great"}, headers=KEY)
    client.get("/health")
    client.get("/no-such-path-xyz")
    text = client.get("/metrics").text
    count_lines = [
        line for line in text.splitlines()
        if line.startswith("gateway_http_request_duration_seconds_count")
    ]
    assert count_lines  # histogram is published
    assert any(
        'route="/v1/classify"' in line and 'method="POST"' in line
        and 'status="200"' in line
        for line in count_lines
    )
    assert any(
        'route="/health"' in line and 'method="GET"' in line
        and 'status="200"' in line
        for line in count_lines
    )
    # Unknown paths must not create one series per URL: they collapse.
    assert any(
        'route="unmatched"' in line and 'method="GET"' in line
        and 'status="404"' in line
        for line in count_lines
    )
    assert not any("/no-such-path-xyz" in line for line in text.splitlines())

def test_unhandled_error_counted_as_500(monkeypatch):
    from app import backends

    def explode(text):
        raise RuntimeError("mock exploded")

    monkeypatch.setattr(backends, "mock_classify", explode)
    quiet_client = TestClient(app, raise_server_exceptions=False)
    resp = quiet_client.post(
        "/v1/classify", json={"text": "great"}, headers={"X-API-Key": "key-b"}
    )
    assert resp.status_code == 500
    text = client.get("/metrics").text
    assert any(
        line.startswith("gateway_http_request_duration_seconds_count")
        and 'route="/v1/classify"' in line
        and 'status="500"' in line
        for line in text.splitlines()
    )

def test_chat_rejects_blank_message_content():
    resp = client.post(
        "/v1/chat",
        json={"messages": [{"role": "user", "content": "   "}]},
        headers=KEY_B,
    )
    assert resp.status_code == 422
