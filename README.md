# LLM Inference Gateway v2

[![CI](https://github.com/Mohd-Mujeeb009/LLM-inference-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/Mohd-Mujeeb009/LLM-inference-gateway/actions/workflows/ci.yml)
[![CodeQL](https://github.com/Mohd-Mujeeb009/LLM-inference-gateway/actions/workflows/codeql.yml/badge.svg)](https://github.com/Mohd-Mujeeb009/LLM-inference-gateway/actions/workflows/codeql.yml)

A reliability-focused OpenAI-style API gateway with **two operating modes**:
a free deterministic mock demo and an opt-in live HTTPS provider adapter.
Redis provides shared request quotas and an exact-match TTL/LRU cache;
PostgreSQL persists per-key usage. The interactive dashboard calls the actual
gateway, not a browser simulation.

## Run the free demo

Requires Docker and Docker Compose.

```bash
git clone https://github.com/Mohd-Mujeeb009/LLM-inference-gateway.git
cd LLM-inference-gateway
docker compose up --build
```

Open **http://localhost:8000/**, enter `gw_demo_key` and click **Connect**.
Send the same request twice: cache MISS followed by HIT. Select SSE to
inspect streaming; mock responses are echoes, not AI-generated text.
The dashboard shows latency, per-key totals, cache hits, provider circuit
state and quota refusals. API docs: http://localhost:8000/docs.
Prometheus: http://localhost:9090. All published ports bind to loopback.

```bash
curl -i http://localhost:8000/v1/chat/completions \
  -H 'Authorization: Bearer gw_demo_key' \
  -H 'Content-Type: application/json' \
  -d '{"model":"demo","messages":[{"role":"user","content":"hello"}]}'
```

Stop with `docker compose down`. Redis and PostgreSQL volumes are retained;
`docker compose down -v` **deletes demo state**.

### Demonstrate reliability

Copy `.env.example` to `.env` (gitignored). Set
`GATEWAY_PRIMARY_FAILURE_RATE=1` and recreate the gateway using
`docker compose up -d --force-recreate gateway`. Use unique prompts to
bypass existing cache entries; primary attempts fail, the breaker opens
after three failures, and fallback handles misses. Restore 0 and recreate
to reset the mock. Set `GATEWAY_REQUESTS_PER_MINUTE=2` and repeat ×5 to
see HTTP 429. For timeout fallback set `GATEWAY_PRIMARY_LATENCY_MS=500`
and `GATEWAY_PROVIDER_TIMEOUT_SECONDS=0.1`.

## Enable real providers (optional; may cost money)

Supply your own API credentials. Do not put them in Git, client-side code,
screenshots, or chat requests. Configure the server's private `.env`:

```dotenv
GATEWAY_MODE=real
GATEWAY_API_KEYS=replace_with_a_random_private_key_at_least_24_characters
GATEWAY_REAL_MODEL=gateway-model
GATEWAY_PRIMARY_URL=https://your-provider.example/v1
GATEWAY_PRIMARY_API_KEY=your_provider_secret
GATEWAY_PRIMARY_MODEL=your_accessible_model
# optional backup (all three required if enabled)
# GATEWAY_FALLBACK_URL=https://your-backup.example/v1
# GATEWAY_FALLBACK_API_KEY=your_backup_secret
# GATEWAY_FALLBACK_MODEL=your_backup_model
GATEWAY_PROVIDER_TIMEOUT_SECONDS=60
```

Generate a random gateway key locally with
`python -c "import secrets; print(secrets.token_urlsafe(32))"`.
Choose providers that implement the OpenAI-style
`POST /chat/completions` endpoint and text SSE contract. The base URL must
be HTTPS and include any API version path. The gateway maps the exposed
alias to each provider's configured model so callers cannot choose arbitrary
paid models. Set `GATEWAY_STREAM_USAGE=false` if your provider does not
accept `stream_options.include_usage`. Restart the stack.
In the dashboard use the **gateway key**, not the provider key. Real-mode
actions confirm before sending a request; bursts are disabled. No paid
provider calls are performed by the tests.

## Architecture

```mermaid
flowchart TD
 Client[Dashboard or API client] --> Gateway[FastAPI + bearer auth]
 Gateway --> Redis[Redis atomic quota and TTL/LRU cache]
 Redis -->|cache miss| Router[Async router + circuit breakers]
 Router --> Primary[Primary mock or HTTPS provider]
 Router --> Backup[Optional fallback]
 Primary --> Output[JSON or SSE chunks]
 Backup --> Output
 Redis -->|cache hit| Output
 Output --> PG[(PostgreSQL usage)]
 Output --> Client
 Gateway --> Metrics[Prometheus]
```

| Core CSE topic | Implementation |
|---|---|
| Data structures | Hash maps, LRU, deque, Redis sorted set |
| OS/concurrency | asyncio, bounded in-flight requests, cancellation, race-safe permits |
| Networks | HTTP, HTTPS, SSE, timeout, failover |
| DBMS | Redis Lua atomicity; PostgreSQL transactions and composite index |
| Software engineering | Regression tests, actual HTTP integration tests, CI and benchmark |

## API and source

| Endpoint | Purpose |
|---|---|
| GET / | Live request dashboard |
| POST /v1/chat/completions | JSON or SSE chat response |
| GET /v1/usage | Caller-scoped usage, latest 100 events with DB |
| GET /v1/status | Authenticated provider state and storage mode |
| GET /healthz /readyz | Process health and storage connectivity |
| GET /metrics | Prometheus metrics |

Source walkthrough: [architecture](docs/architecture.md).
Benchmarks: [results](docs/results.md). Source modules: `app/core.py`,
`app/providers.py`, `app/stores.py`, `app/main.py`, `app/dashboard.html`.

## Local development & tests

Python 3.12+. A plain Uvicorn run defaults to local in-memory stores.

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows: .venv\Scripts\Activate.ps1
python -m pip install -e '.[dev]'
python -m ruff check .
python -m mypy app
python -m pytest --cov=app --cov-fail-under=85
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Set `TEST_REDIS_URL` and `TEST_DATABASE_URL` for the two real-storage
integration tests (use dedicated test services/databases). CI starts both
services and tests two actual Uvicorn replicas against one shared store.
HTTP benchmark: `python benchmarks/http_bench.py --requests 200 --clients 1 8`.

## Limits and deployment

- One Redis primary, one PostgreSQL instance; no HA or Redis Cluster.
  Cache uses Redis TTL + sorted-set LRU; it is not semantic/vector search.
  Set a unique namespace for each deployment and change it when provider
  routing/configuration changes. Redis is shared; breaker/in-flight state
  remains per process. No automatic local fallback when shared storage fails.
- PostgreSQL records completed requests, including cache hits. Counts are
  application usage, not invoices. Interrupted streams may incur provider
  charges without a completed usage record; no exactly-once billing,
  retention policy or idempotency key yet. Mock/missing usage is estimated.
- Actual upstream streaming is supported in real mode; mock/cache hits
  replay buffered text. Failover happens only before stream headers; an
  interrupted stream emits an error rather than restarting with another
  provider. Upstream timeouts can be ambiguous and fallback may incur extra
  charges. Only text chat subset is supported (no tools or multimodal input).
- Compose credentials and volumes are for a **local demo only**. For public
  deployment use TLS, strong keys, secret-backed storage URLs, Redis ACLs,
  real DB credentials/retention, ingress body limits, tenant authorization,
  secure metrics, provider spend limits, monitoring and HA. The default
  gateway is loopback-only, not a public hosted service.
