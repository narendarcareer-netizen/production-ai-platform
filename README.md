# Production AI Platform — Gateway, CI/CD, Autoscaling

The capstone of a 5-project AI Infrastructure portfolio: one production-style
**gateway** in front of the earlier model services, with the platform concerns
handled once, in one place — API-key auth, per-key rate limiting, weighted
canary routing across model versions, per-backend circuit breakers with
fallbacks, Prometheus metrics, a CI/CD pipeline, and Kubernetes autoscaling.

```
  client ──► Ingress ──► ┌─────────────────────────────────────────┐
              (nginx)    │  ai-platform-gateway (FastAPI, :8000)   │
                         │  auth → rate limit → canary pick        │
                         │  /v1/classify        /v1/chat           │
                         │  /health /ready /platform/status        │
                         │  /metrics (Prometheus)                  │
                         └───────┬──────────────────┬──────────────┘
                    circuit      │                  │  circuit
                    breaker      ▼                  ▼  breaker
                    ┌──────────────────┐  ┌──────────────────┐
                    │ sentiment svc    │  │ LLM svc (vLLM)   │
                    │ (Project 1)      │  │ (Project 3)      │
                    └──────────────────┘  └──────────────────┘
   HPA: 3→10 replicas on CPU/memory · PDB: ≥2 always up
   CI: pytest + manifest validation · CD: image → GHCR (SHA-tagged)
```

Backends default to **deterministic in-process mocks** (a lexicon classifier
and an echo chat — honest stand-ins, not models) so the platform runs anywhere.
Set `CLASSIFY_BACKEND_URL` / `CHAT_BACKEND_URL` and the same gateway proxies
to the real services (Project 1's `/predict`, Project 3's
`/v1/chat/completions`) with no code change.

## What it does

| Endpoint | Purpose |
|---|---|
| `GET /health` | Liveness probe — process is up |
| `GET /ready` | Readiness probe — 503 if any backend circuit is open |
| `GET /version` | Service version + uptime (rollout checks) |
| `GET /platform/status` | Operator view: backend modes, canary weights, breaker states, rate-limit config |
| `GET /v1/models` | Canary model versions with weights + traffic-share % |
| `POST /v1/classify` | `{text}` → `{label, confidence, model_version, served_by, latency_ms}` (API key required) |
| `POST /v1/chat` | `{messages:[{role,content}]}` → `{reply, model_version, served_by, latency_ms}` (API key required) |
| `GET /metrics` | Prometheus: `gateway_requests_total{route,model_version,status}`, latency histogram, `gateway_rate_limited_total`, `gateway_auth_rejected_total`, `gateway_backend_errors_total`, `gateway_fallback_total{backend}`, `gateway_circuit_breaker_state`, `gateway_inflight_requests`, `gateway_rate_limiter_buckets` |

`served_by` tells you who answered: `mock`, `backend`, or `fallback` (the
backend failed or its circuit was open, so the mock answered instead of
erroring the caller). Every response carries an `X-Request-ID` header, and
classify/chat responses echo provenance in `X-Served-By` (plus the serving
version in `X-Model-Version`) so access logs show it without bodies.
`gateway_fallback_total` counts fallback-served responses per backend —
the share of traffic on fallback is the user-impact alert signal.

## Platform features, honestly scoped

- **Auth** — `X-API-Key` against `API_KEYS` (comma-separated). Empty = auth
  disabled for local dev, with a loud startup warning. Keys are never logged
  or used as metric labels.
- **Rate limiting** — per-key token bucket (`RATE_LIMIT_CAPACITY` burst,
  `RATE_LIMIT_REFILL_PER_SEC` steady). Over limit → `429` + `Retry-After`.
  In-memory/per-replica by design: production multi-replica limiting belongs
  in Redis or the ingress controller; `RateLimiter.allow()` is the seam.
- **Canary routing** — `CANARY_WEIGHTS="v1=90,v2=10"` splits traffic across
  model versions by a stable hash of the request id (same id → same version,
  retry-safe). Ship v2 at 10%, compare its `gateway_requests_total` /
  latency split, then raise it. Roll back by editing the ConfigMap.
- **Circuit breakers** — per backend: open after `BREAKER_FAILURE_THRESHOLD`
  consecutive failures, one trial call after `BREAKER_RESET_SECONDS`.
  While open, callers get the fallback immediately instead of timeouts.
- **Autoscaling** — HPA 3→10 replicas at 70% CPU / 80% memory with a
  5-minute scale-down stabilization window; PDB keeps ≥2 pods during drains.

## Configuration

| Env var | Default | Meaning |
|---|---|---|
| `API_KEYS` | *(empty = auth off)* | Comma-separated accepted API keys |
| `RATE_LIMIT_CAPACITY` | `20` | Token-bucket burst size per key |
| `RATE_LIMIT_REFILL_PER_SEC` | `5` | Token refill rate per key |
| `CANARY_WEIGHTS` | `v1=90,v2=10` | Model-version traffic split |
| `CLASSIFY_BACKEND_URL` | *(empty = mock)* | Base URL of the sentiment service |
| `CHAT_BACKEND_URL` | *(empty = mock)* | Base URL of the LLM service |
| `BACKEND_TIMEOUT_SECONDS` | `5` | Per-call backend timeout |
| `BREAKER_FAILURE_THRESHOLD` | `3` | Failures before a circuit opens |
| `BREAKER_RESET_SECONDS` | `30` | Open → half-open trial delay |

## Run it locally

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
API_KEYS=demo-key uvicorn app.main:app --host 0.0.0.0 --port 8000
```

```bash
curl -s localhost:8000/health
curl -s -X POST localhost:8000/v1/classify -H 'Content-Type: application/json' \
  -H 'X-API-Key: demo-key' -d '{"text": "I love this, it is great"}'
# {"label":"positive","confidence":0.75,"model_version":"mock-lexicon-v1+canary-v1","served_by":"mock",...}
curl -s localhost:8000/platform/status
API_KEY=demo-key ./scripts/smoke.sh   # full smoke: 401 check, classify, chat, metrics
```

Or the whole stack with Prometheus:

```bash
docker compose up --build
# gateway :8000, Prometheus :9090 → query gateway_requests_total
```

## Deploy to Kubernetes (kind / minikube)

```bash
docker build -t production-ai-platform:latest .
kind create cluster --name ai-infra
kind load docker-image production-ai-platform:latest --name ai-infra
kubectl apply -f k8s/namespace.yaml -f k8s/configmap.yaml
kubectl -n ai-platform create secret generic ai-platform-secrets \
  --from-literal=API_KEYS="key-one,key-two"
kubectl apply -f k8s/deployment.yaml -f k8s/service.yaml -f k8s/hpa.yaml -f k8s/pdb.yaml
kubectl -n ai-platform get pods -l app=ai-platform-gateway
kubectl -n ai-platform port-forward svc/ai-platform-gateway 8080:80
curl -s localhost:8080/health
```

Optional: `k8s/ingress.yaml` (needs ingress-nginx) and
`k8s/networkpolicy.yaml` (default-deny + gateway allowances). To front the
real services, set `CLASSIFY_BACKEND_URL` / `CHAT_BACKEND_URL` in
`k8s/configmap.yaml` to their in-cluster Service URLs.

## CI/CD

- **CI** (`.github/workflows/ci.yml`): pytest + Kubernetes manifest YAML
  validation on every push/PR.
- **CD** (`.github/workflows/cd.yml`): builds the image and pushes it to
  GHCR tagged with the git SHA on merge to `main`. The deploy job is
  commented out on purpose — this portfolio has no live cluster wired up,
  and a pipeline that pretends to deploy would be dishonest. The file
  shows exactly what to uncomment (kubeconfig secret + `kubectl set image`
  + rollout status) to make it real.

## Tests

```bash
pytest -q
# 33 passed
```

Covers: token-bucket burst/refill/per-key isolation, breaker
open/half-open/recover/re-open, canary determinism + weight distribution,
mock backends, auth 401s, 429 + `Retry-After`, metrics exposure, and
canary stability per request id.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `401 missing or invalid API key` | `API_KEYS` is set but the `X-API-Key` header is missing/wrong |
| `429 rate limit exceeded` | Key exhausted its bucket — wait for `Retry-After`, or raise `RATE_LIMIT_*` |
| `served_by: "fallback"` | Backend URL unreachable or circuit open — check `/platform/status` breaker state |
| `/ready` returns 503 | A circuit breaker is open; it half-opens after `BREAKER_RESET_SECONDS` |
| HPA shows `<unknown>` | metrics-server not installed in the cluster |
| Canary split looks off | Weights are per request-id hash; small samples are noisy — check `/metrics` over more traffic |

## Verified on this build

- `pytest`: **37/37 pass** (unit + gateway integration).
- Live smoke: server booted, 401 without a key, classify/chat answered,
  `/platform/status` and `/metrics` correct (`scripts/smoke.sh` → SMOKE OK).
  `gateway_http_request_duration_seconds` publishes per route template
  (unknown paths collapse to `unmatched`); classify/chat responses carry
  the serving version in the `X-Model-Version` header.
- Circuit-breaker fallback verified live: with `CLASSIFY_BACKEND_URL`
  pointed at a dead port, calls returned `served_by: "fallback"`, the
  breaker opened, and `/ready` went 503.
- K8s manifests, compose file, and workflows: YAML-validated (13 files).
- `docker build` / `kubectl apply` / GHCR push were **not** run in this
  environment (no Docker or cluster here) — run them on your own machine
  with the commands above.

## The portfolio

1. `ai-fastapi-docker-k8s` — containerized inference service (Docker + K8s)
2. `aws-ai-infrastructure-terraform` — VPC/EKS/IAM/ECR/S3 with Terraform
3. `gpu-llm-inference-vllm` — GPU LLM serving with vLLM
4. `ai-infrastructure-monitoring` — Prometheus/Grafana observability
5. **`production-ai-platform`** (this repo) — gateway + CI/CD + autoscaling
