# LLM Inference Gateway

[![CI](https://github.com/Mohd-Mujeeb009/LLM-inference-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/Mohd-Mujeeb009/LLM-inference-gateway/actions/workflows/ci.yml)
[![CodeQL](https://github.com/Mohd-Mujeeb009/LLM-inference-gateway/actions/workflows/codeql.yml/badge.svg)](https://github.com/Mohd-Mujeeb009/LLM-inference-gateway/actions/workflows/codeql.yml)

A reliability-focused FastAPI gateway with an OpenAI-style chat endpoint. The
free local profile uses two **mock** providers, not real LLMs. It demonstrates
authentication, per-key token-bucket quotas, a bounded exact-match TTL/LRU cache,
ordered provider fallback, timeout isolation, concurrency limits, generation-safe
circuit breakers, buffered SSE, scoped usage and Prometheus metrics.

## Quick start

```bash
docker compose up --build
```

In another terminal run `python scripts/demo.py`, or open the interactive API
documentation at http://localhost:8000/docs. Click **Authorize** and enter
`gw_demo_key` before using Try it out. The
Compose ports bind to loopback only. Run `docker compose down` to stop.

```bash
curl -i http://localhost:8000/v1/chat/completions \
  -H 'Authorization: Bearer gw_demo_key' \
  -H 'Content-Type: application/json' \
  -d '{"model":"demo","messages":[{"role":"user","content":"hello"}]}'
```

Repeat the exact request to see `X-Cache: HIT`. The response is an echo with a
mock-provider prefix, not generated intelligence. Add `"stream":true` to the
JSON and use `curl -N` to see SSE. It streams a completed response, not upstream
generation. An OpenAI SDK can target the compatible subset at
`http://localhost:8000/v1`.

| Endpoint | Purpose |
|---|---|
| POST /v1/chat/completions | Authenticated model request |
| GET /v1/usage | Authenticated recent usage for your key |
| GET /healthz, /readyz | Process health / local initialization |
| GET /metrics | Prometheus metrics (local demo only) |

## Local development

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -e '.[dev]'
python -m ruff check .
python -m mypy app
python -m pytest --cov=app --cov-fail-under=85
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

To force failover, set `GATEWAY_PRIMARY_FAILURE_RATE=1` before starting Uvicorn.
To demonstrate timeout fallback set `GATEWAY_PRIMARY_LATENCY_MS=500` and
`GATEWAY_PROVIDER_TIMEOUT_SECONDS=0.1`. Use fresh prompts to bypass the cache.
To demonstrate quotas set `GATEWAY_REQUESTS_PER_MINUTE=2` and submit three quick
requests with the same key; expect a 429. Environment changes require restarting
the server. Other settings include `GATEWAY_CACHE_MAX_ENTRIES` (1024) and
`GATEWAY_PROVIDER_MAX_INFLIGHT` (32 per provider).

## Reproduce benchmark

```bash
python benchmarks/http_bench.py --requests 200 --clients 1 8
```

The script starts separate loopback Uvicorn processes, validates results and
writes a CSV. See [measured results](docs/results.md) and
[architecture + source walkthrough](docs/architecture.md).

## Scope and limitations

This is a single-process engineering demo. Token counts are word-based
estimates, not billable model tokens; usage is a global capped recent-event
buffer filtered by caller. State is lost on restart and is not shared between
workers. Cache is exact-match; no embeddings or semantic matching.
Redis/PostgreSQL containers are optional extension scaffolding
(`docker compose --profile extensions up`), not active stores.
Provider YAML is an example, not loaded by the mock router. Real-provider
credentials, upstream SSE, durable state, TLS, body-size limits at the reverse
proxy, abuse protection and multi-worker coordination are future work.
Do not deploy publicly with the demo key.
