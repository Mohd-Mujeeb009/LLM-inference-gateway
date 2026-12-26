import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.core import (
    CircuitBreaker,
    CircuitState,
    MockProvider,
    ProviderError,
    Router,
    SemanticCache,
    TokenBucketLimiter,
)
from app.main import app
from app.schemas import ChatRequest, Message


def test_chat_cache_and_auth() -> None:
    with TestClient(app) as client:
        body = {"model": "llama-3.3-70b", "messages": [{"role": "user", "content": "hello"}]}
        assert client.post("/v1/chat/completions", json=body).status_code == 401
        first = client.post(
            "/v1/chat/completions", json=body, headers={"Authorization": "Bearer gw_demo_key"}
        )
        second = client.post(
            "/v1/chat/completions", json=body, headers={"Authorization": "Bearer gw_demo_key"}
        )
        assert first.status_code == 200 and first.headers["X-Cache"] == "MISS"
        assert second.status_code == 200 and second.headers["X-Cache"] == "HIT"


def test_openai_stream_contract() -> None:
    with TestClient(app) as client:
        body = {
            "model": "llama-3.3-70b",
            "messages": [{"role": "user", "content": "stream me"}],
            "stream": True,
        }
        with client.stream(
            "POST",
            "/v1/chat/completions",
            json=body,
            headers={"Authorization": "Bearer gw_demo_key"},
        ) as response:
            text = "".join(response.iter_text())
        assert response.status_code == 200 and "data: [DONE]" in text


def test_breaker_transitions() -> None:
    breaker = CircuitBreaker(threshold=2, recovery_seconds=0)
    first = breaker.acquire()
    assert first is not None
    breaker.finish(first, "failure")
    second = breaker.acquire()
    assert second is not None
    breaker.finish(second, "failure")
    assert breaker.state is CircuitState.OPEN
    probe = breaker.acquire()
    assert probe is not None and breaker.state is CircuitState.HALF_OPEN
    assert breaker.acquire() is None
    breaker.finish(probe, "success")
    assert breaker.state is CircuitState.CLOSED


def test_fallback() -> None:
    async def run() -> None:
        router = Router([MockProvider("bad", 0, 1), MockProvider("good", 0, 0)])
        body = ChatRequest(model="m", messages=[Message(role="user", content="x")])
        answer, provider, fallback = await router.complete(body)
        assert answer and provider == "good" and fallback

    asyncio.run(run())


def test_limiter() -> None:
    async def run() -> None:
        limiter = TokenBucketLimiter(2, 60)
        assert (await limiter.check("k"))[0]
        assert (await limiter.check("k"))[0]
        assert not (await limiter.check("k"))[0]

    asyncio.run(run())


def test_temperature_skips_cache() -> None:
    cache = SemanticCache(60)
    body = ChatRequest(model="m", temperature=0.8, messages=[Message(role="user", content="x")])
    cache.put(body, "answer")
    assert cache.get(body) is None


def make_body(content: str = "hello") -> ChatRequest:
    return ChatRequest(model="m", messages=[Message(role="user", content=content)])


def test_cache_identity_and_lru() -> None:
    cache = SemanticCache(60, 2)
    a = make_body()
    cache.put(a, "private", "tenant-a")
    assert cache.get(a, "tenant-b") is None
    assert cache.get(make_body("Hello"), "tenant-a") is None
    assert cache.get(a.model_copy(update={"max_tokens": 1}), "tenant-a") is None
    assert cache.get(a.model_copy(update={"temperature": 0.9}), "tenant-a") is None
    history = a.model_copy(
        update={"messages": [Message(role="assistant", content="previous"), *a.messages]}
    )
    assert cache.get(history, "tenant-a") is None
    b, c = make_body("b"), make_body("c")
    cache.put(b, "b", "tenant-a")
    assert cache.get(a, "tenant-a") == "private"
    cache.put(c, "c", "tenant-a")
    assert cache.get(b, "tenant-a") is None
    assert cache.get(a, "tenant-a") == "private"


def test_expired_cache() -> None:
    cache = SemanticCache(0)
    a = make_body()
    cache.put(a, "expired")
    assert cache.get(a) is None


def test_stale_success_does_not_close_open_breaker() -> None:
    breaker = CircuitBreaker(threshold=1, recovery_seconds=0)
    stale, failing = breaker.acquire(), breaker.acquire()
    assert stale is not None and failing is not None
    breaker.finish(failing, "failure")
    breaker.finish(stale, "success")
    assert breaker.state is CircuitState.OPEN
    trial = breaker.acquire()
    assert trial is not None
    breaker.finish(trial, "cancelled")
    assert breaker.state is CircuitState.OPEN


@pytest.mark.asyncio
async def test_timeout_fallback_and_all_failed() -> None:
    router = Router([MockProvider("slow", 100), MockProvider("fast", 0)], 0.01)
    _, provider, fallback = await router.complete(make_body())
    assert provider == "fast" and fallback
    assert router.breakers["slow"].failures == 1
    assert not any(router.inflight.values())
    with pytest.raises(ProviderError):
        await Router([MockProvider("bad", 0, 1)]).complete(make_body())


@pytest.mark.asyncio
async def test_capacity_and_cancellation() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    class BlockingProvider:
        name = "blocked"

        async def complete(self, request: ChatRequest) -> str:
            entered.set()
            await release.wait()
            return "done"

    router = Router([BlockingProvider(), MockProvider("other", 0)], max_inflight=1)
    first = asyncio.create_task(router.complete(make_body()))
    await entered.wait()
    assert (await router.complete(make_body()))[1] == "other"
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert router.inflight["blocked"] == 0
    assert router.breakers["blocked"].failures == 0
    release.set()
    assert (await router.complete(make_body()))[1] == "blocked"


def test_tenant_isolation_and_stream_content(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_API_KEYS", "alice,bob")
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            a = {"Authorization": "Bearer alice"}
            b = {"Authorization": "Bearer bob"}
            body = make_body("Hello  world\nnext line").model_dump()
            original = client.post("/v1/chat/completions", json=body, headers=a)
            assert original.headers["X-Cache"] == "MISS"
            assert client.get("/v1/usage", headers=b).json()["requests"] == 0
            other = client.post("/v1/chat/completions", json=body, headers=b)
            assert other.headers["X-Cache"] == "MISS"
            assert client.get("/v1/usage", headers=a).json()["requests"] == 1
            stream = client.post("/v1/chat/completions", json=body | {"stream": True}, headers=a)
            assert stream.headers["X-Cache"] == "HIT"
            events = [
                json.loads(line[6:])
                for line in stream.text.splitlines()
                if line.startswith("data: {")
            ]
            assert events[0]["choices"][0]["delta"] == {"role": "assistant"}
            assert events[-1]["choices"][0]["finish_reason"] == "stop"
            reconstructed = "".join(e["choices"][0]["delta"].get("content", "") for e in events)
            assert reconstructed == original.json()["choices"][0]["message"]["content"]
    finally:
        get_settings.cache_clear()


def test_http_rate_limit_and_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_REQUESTS_PER_MINUTE", "1")
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            headers = {"Authorization": "Bearer gw_demo_key"}
            body = make_body().model_dump()
            assert (
                client.post("/v1/chat/completions", json=body, headers=headers).status_code == 200
            )
            denied = client.post("/v1/chat/completions", json=body, headers=headers)
            assert denied.status_code == 429
            assert int(denied.headers["Retry-After"]) > 0
            assert 'status="429"' in client.get("/metrics").text
    finally:
        get_settings.cache_clear()


def test_openapi_bearer_and_invalid_key() -> None:
    with TestClient(app) as client:
        schema = client.get("/openapi.json").json()
        assert schema["components"]["securitySchemes"]["HTTPBearer"]["scheme"] == "bearer"
        assert {"HTTPBearer": []} in schema["paths"]["/v1/chat/completions"]["post"]["security"]
        response = client.get("/v1/usage", headers={"Authorization": "Bearer invalid"})
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"
