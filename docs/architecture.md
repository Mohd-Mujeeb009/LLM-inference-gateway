# Architecture and source walkthrough (v1 foundation and v2 extensions)

## What is the problem?

Direct calls from every client to an LLM provider couple applications to one
provider's availability and make quotas, credentials and usage difficult to
manage. A gateway centralizes those responsibilities. This repository models
that gateway without calling paid models.

```mermaid
flowchart TD
    C[Client] --> A[Bearer authentication]
    A --> Q[Per-key token bucket]
    Q -->|Denied| E[HTTP 429 + Retry-After]
    Q -->|Allowed| K[Exact-match TTL + LRU cache]
    K -->|Hit| U[Scoped usage + metrics]
    K -->|Miss| R[Async router]
    R --> P[Primary provider: timeout + capacity + breaker]
    P -->|Success| S[Cache response]
    P -->|Failure or unavailable| F[Fallback provider: timeout + capacity + breaker]
    F -->|Success| S
    F -->|Failure or unavailable| D[HTTP 503]
    S --> U
    U --> J[JSON or buffered SSE]
```

## Source map

| File | Responsibility | CSE concepts |
|---|---|---|
| app/main.py | HTTP, auth, orchestration, response, metrics | Computer networks, HTTP, API design |
| app/schemas.py | Typed request/response validation | OOP, data modelling |
| app/core.py | Provider protocol, router, breakers, bucket, cache, ledger | OS concurrency, state machines, hashing, LRU, queues |
| app/config.py | Validated environment configuration | Configuration and validation |
| tests/test_gateway.py | Deterministic correctness and regression checks | Software testing |
| benchmarks/http_bench.py | Concurrent actual HTTP traffic and latency | Performance engineering |

## Token bucket

For each authenticated key, the limiter stores tokens and the last monotonic
timestamp. Under an asyncio lock it refills by elapsed time times refill rate,
caps at capacity, and consumes one token for an admitted request. It rejects
when fewer than one token is available. This is a **request** quota, not an
LLM-token quota. Average bucket lookup/update is O(1); the number of buckets is
bounded by the configured valid API keys.

## Cache (before and after)

The original SHA-256 identity used model, system text and only the last user
message, converted to lowercase. It ignored the caller, conversation history,
maximum tokens, and temperature on lookup. Distinct conversations could hit
the same entry. The revised key hashes a canonical JSON serialization of the
caller identity plus the entire validated request except the transport-only
stream flag. Both lookups and writes skip temperatures above 0.3.
An OrderedDict maintains LRU ordering with average O(1) lookup and eviction
after hashing O(request size). The cache has a 1024-entry default bound and
expires entries after 300 seconds by default. Expiration is lazy; expired
entries may remain until accessed or evicted, but the bound remains enforced.
It is not semantic similarity, despite retaining the original class name.

## Circuit breaker and capacity

```mermaid
stateDiagram-v2
    Closed --> Open: failure threshold reached
    Open --> HalfOpen: cooldown elapsed, admit one probe
    HalfOpen --> Closed: probe succeeds
    HalfOpen --> Open: probe fails or is cancelled
```

The original allowed late responses from already-running requests to reset
the state after another request opened the breaker. The new Permit carries an
epoch/generation number. Opening or recovering increments that number and
stale completions cannot mutate a newer state. Admission, counter increments,
and state transitions do not await, so they are atomic with respect to
other coroutines on the same event loop. This is not thread-safe or multi-worker
synchronization. Each provider has a separate in-flight cap; when saturated
it is skipped, not marked failed. The router tries the next provider or returns
503, rather than enqueuing unlimited upstream work. The per-provider timeout
uses asyncio.timeout, and finally releases the capacity slot even on cancellation.
It relies on cancellation-cooperative providers. There are two sequential
provider attempts at most in the default profile.

## Usage and streaming

The ledger uses a deque capped at 10,000 events total. Events are filtered by
hashed API-key identity before returning a caller's recent usage. Summaries are
O(number of retained events). It is not billing data or durable audit storage.
Streaming emits assistant role, exact text fragments, finish reason and DONE
using SSE; upstream mock completion happens first. Metrics now count cache hits
and quota rejects as requests, and remove user-controlled model labels to
prevent model-name label cardinality growth. The request counter covers chat
outcomes after authorization/validation; it does not count every HTTP response.

## v1 test and deployment model (historical)

The original Compose stack used local stores and mock providers. The v2
implementation below supersedes that deployment model; in-memory operation
remains available for Python-only development.

## v2: shared state and actual upstream streaming

The above v1 discussion remains useful for the in-memory path. v2 adds
`app/stores.py` (State), `app/providers.py` (RemoteProvider, RemoteRouter,
StreamLease) and `app/dashboard.html` (live requests). Compose now starts
Redis and PostgreSQL as actual dependencies. A plain Uvicorn run still
uses in-memory adapters unless URLs are configured.

### Redis: shared request quota and cache

The token bucket is one Lua script using Redis server TIME. It refills and
consumes atomically; state expires after a minute of inactivity, by which
time the bucket can be full. All gateway instances configured with the same
namespace, keys and quota share this bucket. Redis retries are disabled to
avoid ambiguous duplicate quota consumption. Cache keys hash all request
fields except stream plus caller identity; a second prefix fingerprints the
provider configuration. SET EX and ZADD happen in one script; the sorted
set bounds the number of entries per routing namespace and evicts the
least-recently accessed key. GET also refreshes LRU ordering. Expiry is TTL,
not sliding TTL. Redis noeviction avoids silently resetting quotas under
memory pressure; storage errors fail closed. One Redis primary is assumed.

### PostgreSQL: durable per-key usage

Startup creates the table and tenant/namespace/ID index under a PostgreSQL
transaction advisory lock so simultaneous startups do not race. Each
successful response records timestamp, hashed key identity, model, provider,
prompt and completion counts, cached/estimated flags. The summary uses a
repeatable-read transaction and indexes to return consistent totals plus a
bounded latest-100 event list. No prompts or provider secrets are stored in
the usage table. Cached responses count as logical application usage, not
provider billing. Automatic schema creation is a demo migration strategy.

### Remote adapters and streaming

The operator sets allowed model aliases and upstream HTTPS URLs/keys.
A shared AsyncClient makes real requests; credentials never come from the
caller or appear in response errors. Nonstream responses parse and validate
the upstream content, finish reason and usage. Streaming parses SSE data
frames incrementally and returns a lease after the first valid upstream
event, retaining the provider's capacity slot until completion or
cancellation. The lease enforces the original deadline, releases the slot
in finally, and updates the generation-safe breaker. Once headers are
sent, failure returns a stream error without DONE; no second provider
is spliced in. A completed stream can populate the exact-match cache.
Usage is recorded only for completed responses; provider usage is used
when available, otherwise a word-count estimate.

### Dashboard and evidence

The same-origin dashboard calls /v1/status, /v1/usage and the chat API.
It never needs provider credentials. It shows observed HTTP/cache status,
latency and reported breaker state; no fabricated measurements.
CI uses locally declared Redis/Postgres services, tests shared state and
two Uvicorn processes, plus mocked HTTPS upstream contracts (no real
provider call or cost). See README for limitations.
