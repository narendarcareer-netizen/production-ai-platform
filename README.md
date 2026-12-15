# production-ai-platform

I built this as the last piece of a five-project AI infrastructure
portfolio. The earlier projects each stand on their own — a containerized
inference service, Terraform for AWS, a vLLM setup, Prometheus/Grafana
monitoring. This one ties them together: a single FastAPI gateway that sits
in front of the model services and handles the boring platform work once,
instead of every service re-implementing it.

A request comes in, gets checked for an API key, gets rate-limited, gets
assigned a model version by the canary router, and then goes to a backend —
or to a fallback if that backend is having a bad day. Everything is counted
in Prometheus along the way.

```
client ──► gateway (FastAPI, :8000) ──► classify backend (Project 1 style)
              auth, rate limit,     └──► chat backend (Project 3 style)
              canary, breakers,
              metrics
```

Out of the box there are no real backends. The classify endpoint runs a
small lexicon scorer and the chat endpoint echoes your last message back.
Those are stand-ins, and they say so (`mock-lexicon-v1`, `mock-echo-v1` in
the response). The point is that the gateway runs anywhere — a laptop, CI —
without needing a GPU or another service up. Point
`CLASSIFY_BACKEND_URL` at a service that answers `POST /predict`, or
`CHAT_BACKEND_URL` at an OpenAI-shaped `/v1/chat/completions`, and the same
gateway proxies to them. No code change.

## Running it

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
API_KEYS=demo-key uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Then poke at it:

```bash
curl -s localhost:8000/health
curl -s -X POST localhost:8000/v1/classify -H 'Content-Type: application/json' \
  -H 'X-API-Key: demo-key' -d '{"text": "I love this, it is great"}'
curl -s localhost:8000/platform/status
API_KEY=demo-key ./scripts/smoke.sh
```

The smoke script checks the 401 path, classify, chat, status, and that the
metrics endpoint has the gateway series in it. If you'd rather see the
metrics in Prometheus, `docker compose up --build` brings up the gateway on
:8000 and Prometheus on :9090 — query `gateway_requests_total`.

Tests are just `pytest -q` (39 tests: the token bucket, breaker state
machine, canary hashing, config parsing, and the gateway endpoints end to
end through the mock backends — including that a handler crash still
lands in the duration histogram as a 500, and that whitespace-only chat
messages are rejected like blank classify text).

## How the gateway pieces work

**Auth** is an `X-API-Key` header checked against `API_KEYS`. If
`API_KEYS` is empty, auth is off and the gateway logs a warning at startup —
that's for local dev only. Keys never end up in logs or metric labels.

**Rate limiting** is a token bucket per API key: burst up to
`RATE_LIMIT_CAPACITY` (20 by default), refilling at
`RATE_LIMIT_REFILL_PER_SEC` (5). Over the limit you get a 429 with
`Retry-After`. The buckets live in memory, which means per-replica — fine
for this scale, wrong for a real multi-replica deployment. `RateLimiter`
in `app/ratelimit.py` is the seam where Redis or the ingress controller
would take over.

**Canary routing** splits traffic across model versions by weight —
`CANARY_WEIGHTS="v1=90,v2=10"` sends roughly 10% to v2. The pick is a
SHA-256 hash of the request id, so the same request id always lands on the
same version. That matters for retries: a retried request doesn't flip
versions mid-flight. To roll out, raise v2's weight and watch its latency
and error split in the metrics; to roll back, set it to 0. In Kubernetes
that's a ConfigMap edit, no redeploy.

**Circuit breakers** sit in front of each backend. Three consecutive
failures (configurable) and the breaker opens; after 30 seconds it lets one
trial call through. While it's open, callers don't wait on timeouts — they
get the mock fallback immediately, with `"served_by": "fallback"` in the
response so it's obvious what happened. That field is the first thing I
check when an answer looks wrong, which is also why it's echoed in the
`X-Served-By` header (along with `X-Model-Version` and `X-Request-ID`) —
access logs tend to capture headers, not bodies.

One design choice worth knowing: `/ready` returns 503 while any breaker is
open. The gateway could keep serving fallbacks and call itself ready, but
then Kubernetes would never see the degradation. I'd rather have the
failure visible. `/health` stays a plain liveness check, and
`/platform/status` gives the operator view — backend modes, canary
weights, breaker states, bucket count.

**Metrics** are on `/metrics` in Prometheus format. The ones I actually
look at: `gateway_requests_total{route,model_version,status}` for the
canary split, `gateway_fallback_total{backend}` for how much traffic is
being served by fallbacks (that's the user-impact signal — raw backend
errors include breaker-open rejects that never reached a backend),
`gateway_circuit_breaker_state`, and the rate-limit/auth rejection
counters. HTTP latency is recorded per route template, and unknown paths
collapse into `route="unmatched"` so a port scan can't create a new time
series per URL.

Endpoints, briefly: `GET /health`, `/ready`, `/version`,
`/platform/status`, `/v1/models` (canary versions with traffic shares),
`/metrics`, and the two that need a key — `POST /v1/classify` with
`{"text": ...}` and `POST /v1/chat` with `{"messages": [...]}`.

## Configuration

Everything is environment variables, with defaults that work locally.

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

Bad values fall back to the defaults instead of crashing at startup. A typo
in a ConfigMap (`RATE_LIMIT_CAPACITY=abc`) shouldn't take the gateway down
— it starts with the safe value and you notice from behavior, not from a
CrashLoopBackOff.

## Kubernetes

The manifests in `k8s/` run the gateway with 3 replicas, an HPA scaling to
10 at 70% CPU / 80% memory (with a 5-minute scale-down stabilization window
so it doesn't flap), and a PodDisruptionBudget keeping at least 2 pods up
during drains. Probes hit `/health` and `/ready`. There's also an optional
ingress and a default-deny NetworkPolicy with allowances for the gateway.

On kind, roughly:

```bash
docker build -t production-ai-platform:latest .
kind create cluster --name ai-infra
kind load docker-image production-ai-platform:latest --name ai-infra
kubectl apply -f k8s/namespace.yaml -f k8s/configmap.yaml
kubectl -n ai-platform create secret generic ai-platform-secrets \
  --from-literal=API_KEYS="key-one,key-two"
kubectl apply -f k8s/deployment.yaml -f k8s/service.yaml -f k8s/hpa.yaml -f k8s/pdb.yaml
kubectl -n ai-platform port-forward svc/ai-platform-gateway 8080:80
curl -s localhost:8080/health
```

To front the real services in-cluster, set `CLASSIFY_BACKEND_URL` /
`CHAT_BACKEND_URL` in `k8s/configmap.yaml` to their Service URLs. If the
HPA shows `<unknown>`, metrics-server isn't installed in the cluster.

## CI/CD

CI runs pytest and validates the Kubernetes YAML on every push and PR. CD
builds the image and pushes it to GHCR tagged with the git SHA on merge to
main. The deploy job in `cd.yml` is commented out on purpose — there's no
live cluster wired up for this portfolio, and I'd rather show the exact
steps (`kubectl set image` + rollout status, with a kubeconfig secret) than
have a pipeline pretend to deploy.

## Where to look in the code

`app/main.py` is the gateway itself — middleware, auth, endpoints, and the
fallback logic. The pieces it leans on are small and separate:
`app/router.py` (canary hashing, ~20 lines), `app/breaker.py`,
`app/ratelimit.py`, `app/backends.py` (mocks plus the httpx proxies —
note `trust_env=False`, so proxy env vars on the host can't hijack
cluster-internal calls; that one bit me in an earlier project),
`app/metrics.py`, and `app/config.py` for the env parsing.

## Limits, honestly

This is a portfolio-scale build. I developed and tested it locally; the
tests pass and the smoke script runs clean against a local server, and I
verified the breaker fallback by pointing the classify backend at a dead
port. But `docker build` and `kubectl apply` were not run on the VM I
built this on — no Docker or cluster there — so treat the compose and
Kubernetes paths as written-and-YAML-validated rather than battle-tested.
The rate limiter is per-replica (see above), the mocks are not models, and
there's no persistence, no per-key quotas beyond the bucket, and no TLS
termination in the gateway itself (that's the ingress's job). If a backend
is down you get a fallback answer, not an error — that's deliberate here,
but it's a trade-off worth thinking about before copying the pattern.

## The rest of the portfolio

1. `ai-fastapi-docker-k8s` — containerized inference service
2. `aws-ai-infrastructure-terraform` — VPC/EKS/IAM/ECR/S3 with Terraform
3. `gpu-llm-inference-vllm` — GPU LLM serving with vLLM
4. `ai-infrastructure-monitoring` — Prometheus/Grafana observability
5. `production-ai-platform` — this repo
