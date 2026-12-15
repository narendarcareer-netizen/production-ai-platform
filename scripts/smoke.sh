#!/usr/bin/env bash
# Smoke test against a running gateway (local uvicorn, compose, or k8s).
# Usage: API_KEY=demo-key ./scripts/smoke.sh [base-url]
set -euo pipefail
BASE="${1:-http://localhost:8000}"
KEY="${API_KEY:-demo-key}"

echo "== health =="
curl -sf "$BASE/health" && echo
echo "== classify (no key -> 401 expected) =="
curl -s -o /dev/null -w "%{http_code}\n" -X POST "$BASE/v1/classify" \
  -H 'Content-Type: application/json' -d '{"text": "great"}'
echo "== classify (with key) =="
curl -sf -X POST "$BASE/v1/classify" -H 'Content-Type: application/json' \
  -H "X-API-Key: $KEY" -d '{"text": "I love this, it is great"}' && echo
echo "== chat =="
curl -sf -X POST "$BASE/v1/chat" -H 'Content-Type: application/json' \
  -H "X-API-Key: $KEY" \
  -d '{"messages": [{"role": "user", "content": "hello platform"}]}' && echo
echo "== platform status =="
curl -sf "$BASE/platform/status" && echo
echo "== metrics (gateway series) =="
curl -sf "$BASE/metrics" | grep -E "^gateway_(requests_total|circuit_breaker_state)" | head -10
echo "SMOKE OK"
