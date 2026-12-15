"""Unit tests: rate limiter, circuit breaker, canary router, mock backends."""
import time

import pytest

from app import backends
from app.breaker import BreakerState, CircuitBreaker
from app.config import Settings, _parse_float, _parse_int, _parse_keys, _parse_weights
from app.ratelimit import RateLimiter, TokenBucket
from app.router import pick_version


# ---------------------------------------------------------------- rate limiter

def test_bucket_allows_burst_then_blocks():
    bucket = TokenBucket(capacity=3, refill_per_sec=0)
    assert [bucket.try_consume()[0] for _ in range(3)] == [True, True, True]
    allowed, retry_after = bucket.try_consume()
    assert allowed is False
    assert retry_after > 0


def test_bucket_refills_over_time():
    bucket = TokenBucket(capacity=1, refill_per_sec=50)
    assert bucket.try_consume()[0] is True
    assert bucket.try_consume()[0] is False
    time.sleep(0.05)  # ~2.5 tokens at 50/s, capped at capacity 1
    assert bucket.try_consume()[0] is True


def test_limiter_is_per_key():
    limiter = RateLimiter(capacity=1, refill_per_sec=0)
    assert limiter.allow("alice")[0] is True
    assert limiter.allow("alice")[0] is False
    assert limiter.allow("bob")[0] is True  # separate bucket


def test_limiter_bucket_count_tracks_distinct_keys():
    limiter = RateLimiter(capacity=5, refill_per_sec=1)
    assert limiter.bucket_count() == 0
    limiter.allow("alice")
    limiter.allow("alice")  # same key reuses its bucket
    limiter.allow("bob")
    assert limiter.bucket_count() == 2


# ---------------------------------------------------------------- circuit breaker

def test_breaker_opens_after_threshold():
    breaker = CircuitBreaker(failure_threshold=3, reset_seconds=60)
    assert breaker.allow() is True
    for _ in range(3):
        breaker.record_failure()
    assert breaker.state is BreakerState.OPEN
    assert breaker.allow() is False


def test_breaker_success_resets_failures():
    breaker = CircuitBreaker(failure_threshold=3, reset_seconds=60)
    breaker.record_failure()
    breaker.record_failure()
    breaker.record_success()
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state is BreakerState.CLOSED


def test_breaker_half_open_then_recovers():
    breaker = CircuitBreaker(failure_threshold=1, reset_seconds=0.05)
    breaker.record_failure()
    assert breaker.state is BreakerState.OPEN
    time.sleep(0.06)
    assert breaker.state is BreakerState.HALF_OPEN
    assert breaker.allow() is True
    breaker.record_success()
    assert breaker.state is BreakerState.CLOSED


def test_breaker_half_open_failure_reopens():
    breaker = CircuitBreaker(failure_threshold=1, reset_seconds=0.05)
    breaker.record_failure()
    time.sleep(0.06)
    assert breaker.state is BreakerState.HALF_OPEN
    breaker.record_failure()
    assert breaker.state is BreakerState.OPEN


# ---------------------------------------------------------------- canary router

def test_router_is_deterministic_per_request_id():
    weights = {"v1": 90, "v2": 10}
    assert pick_version("req-123", weights) == pick_version("req-123", weights)


def test_router_respects_weights_approximately():
    weights = {"v1": 90, "v2": 10}
    picks = [pick_version(f"req-{i}", weights) for i in range(2000)]
    v2_share = picks.count("v2") / len(picks)
    assert 0.05 < v2_share < 0.15  # ~10%, generous bounds for hashing


def test_router_single_version():
    assert pick_version("anything", {"v1": 100}) == "v1"


def test_router_rejects_empty_weights():
    with pytest.raises(ValueError):
        pick_version("x", {})


# ---------------------------------------------------------------- config parsing

def test_parse_keys_trims_and_drops_blanks():
    assert _parse_keys(" key-a ,key-b,, key-c ") == {"key-a", "key-b", "key-c"}
    assert _parse_keys("") == frozenset()
    assert _parse_keys(" , ,") == frozenset()


def test_parse_weights_happy_path():
    default = {"v1": 90, "v2": 10}
    assert _parse_weights("v1=90,v2=10", default) == {"v1": 90, "v2": 10}
    assert _parse_weights(" v2 = 25 , v1 = 75 ", default) == {"v1": 75, "v2": 25}
    assert _parse_weights("", default) == default  # unset -> default


def test_parse_weights_junk_falls_back_to_default():
    default = {"v1": 90, "v2": 10}
    assert _parse_weights("nonsense", default) == default
    assert _parse_weights("v1=abc", default) == default
    assert _parse_weights("v1=-5,v2=10", default) == default  # negative weight
    assert _parse_weights("v1=0,v2=0", default) == default  # sums to zero


def test_parse_float_and_int_fallbacks(monkeypatch):
    monkeypatch.setenv("X_FLOAT", "2.5")
    assert _parse_float("X_FLOAT", 5.0, minimum=0.1) == 2.5
    monkeypatch.setenv("X_FLOAT", "abc")
    assert _parse_float("X_FLOAT", 5.0, minimum=0.1) == 5.0  # junk -> default
    monkeypatch.setenv("X_FLOAT", "-1")
    assert _parse_float("X_FLOAT", 5.0, minimum=0.1) == 5.0  # below minimum
    monkeypatch.setenv("X_FLOAT", "")
    assert _parse_float("X_FLOAT", 5.0, minimum=0.1) == 5.0  # unset/blank
    monkeypatch.setenv("X_INT", "7")
    assert _parse_int("X_INT", 3, minimum=1) == 7
    monkeypatch.setenv("X_INT", "3.5")
    assert _parse_int("X_INT", 3, minimum=1) == 3  # not an int -> default
    monkeypatch.setenv("X_INT", "0")
    assert _parse_int("X_INT", 3, minimum=1) == 3  # below minimum


def test_settings_junk_numeric_env_falls_back(monkeypatch):
    # A typo'd ConfigMap value must not crash the gateway at import:
    # Settings() falls back to the safe defaults instead of raising.
    monkeypatch.setenv("RATE_LIMIT_CAPACITY", "abc")
    monkeypatch.setenv("BACKEND_TIMEOUT_SECONDS", "-2")
    monkeypatch.setenv("BREAKER_FAILURE_THRESHOLD", "soon")
    monkeypatch.setenv("BREAKER_RESET_SECONDS", "never")
    s = Settings()
    assert s.rate_limit_capacity == 20.0
    assert s.backend_timeout_seconds == 5.0
    assert s.breaker_failure_threshold == 3
    assert s.breaker_reset_seconds == 30.0


def test_settings_valid_numeric_env_is_used(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_CAPACITY", "50")
    monkeypatch.setenv("BREAKER_FAILURE_THRESHOLD", "5")
    s = Settings()
    assert s.rate_limit_capacity == 50.0
    assert s.breaker_failure_threshold == 5


# ---------------------------------------------------------------- mock backends

def test_mock_classify_positive_negative_neutral():
    assert backends.mock_classify("I love this, it is great")[0] == "positive"
    assert backends.mock_classify("terrible, broken and useless")[0] == "negative"
    assert backends.mock_classify("the package arrived on tuesday")[0] == "neutral"


def test_mock_chat_echoes_last_user_message():
    reply = backends.mock_chat(
        [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"},
         {"role": "user", "content": "what is 2+2?"}]
    )
    assert "what is 2+2?" in reply
