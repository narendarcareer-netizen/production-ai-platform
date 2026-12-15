"""Model backends behind the gateway.

Two modes per capability:
- Mock (default): deterministic in-process stand-ins so the platform
  runs anywhere — CI, a laptop, this demo. The mock classifier is a
  small lexicon scorer; it is NOT a real model and says so in its
  version string.
- HTTP: when CLASSIFY_BACKEND_URL / CHAT_BACKEND_URL are set, calls
  proxy to the real services (Project 1's /predict, Project 3's
  OpenAI-compatible /v1/chat/completions). httpx runs with
  trust_env=False so proxy env vars on the host can never hijack
  cluster-internal calls (a bug Project 4's live smoke test caught).
"""
from __future__ import annotations

import httpx

MOCK_CLASSIFIER_VERSION = "mock-lexicon-v1"
MOCK_CHAT_VERSION = "mock-echo-v1"

_POSITIVE = {
    "love", "great", "excellent", "fantastic", "wonderful", "best",
    "happy", "perfect", "amazing", "good", "awesome", "brilliant",
}
_NEGATIVE = {
    "hate", "terrible", "awful", "worst", "bad", "broken", "useless",
    "disappointed", "poor", "horrible", "slow", "buggy",
}


class BackendError(Exception):
    """A backend call failed (network, timeout, or non-200 response)."""


def mock_classify(text: str) -> tuple[str, float]:
    """Lexicon scorer: (label, confidence). Deterministic, dependency-free."""
    words = {w.strip(".,!?;:\"'()").lower() for w in text.split()}
    pos = len(words & _POSITIVE)
    neg = len(words & _NEGATIVE)
    if pos == neg:
        return "neutral", 0.5
    label = "positive" if pos > neg else "negative"
    confidence = round(0.55 + 0.1 * abs(pos - neg), 4)
    return label, min(confidence, 0.99)


def mock_chat(messages: list[dict]) -> str:
    """Deterministic echo-style reply from the last user message."""
    last_user = next(
        (m.get("content", "") for m in reversed(messages) if m.get("role") == "user"),
        "",
    )
    return f"[mock] You said: {last_user[:200]}"


async def http_classify(url: str, text: str, timeout: float) -> tuple[str, float, str]:
    """Proxy to a Project-1-style service: POST {url}/predict."""
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
            resp = await client.post(f"{url}/predict", json={"text": text})
            resp.raise_for_status()
            data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise BackendError(f"classify backend failed: {exc}") from exc
    return data["label"], float(data["confidence"]), data.get("model_version", "unknown")


async def http_chat(url: str, messages: list[dict], model: str, timeout: float) -> str:
    """Proxy to a Project-3-style service: POST {url}/v1/chat/completions."""
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
            resp = await client.post(
                f"{url}/v1/chat/completions",
                json={"model": model, "messages": messages},
            )
            resp.raise_for_status()
            data = resp.json()
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
        raise BackendError(f"chat backend failed: {exc}") from exc
    return data["choices"][0]["message"]["content"]
