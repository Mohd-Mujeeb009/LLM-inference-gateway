# Architecture and source walkthrough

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

## Test and deployment model

The default Compose stack serves the gateway and monitoring on loopback.
Redis/Postgres remain optional scaffolding. No shared quotas or cache are
claimed. See README for limits and next steps, including real HTTP-provider
adapters (with actual usage), upstream token streaming and integration with
a distributed store.
