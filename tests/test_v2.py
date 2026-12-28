import asyncio
import json
from uuid import uuid4

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

from app.config import Settings, get_settings
from app.core import ProviderError
from app.main import app
from app.providers import RemoteProvider, RemoteRouter
from app.schemas import ChatRequest, Message
from app.stores import State, StorageError

KEY = "test-gateway-secret-not-a-real-key"
HEADERS = {"Authorization": f"Bearer {KEY}"}
PRIMARY = "https://primary.example/v1/chat/completions"
FALLBACK = "https://fallback.example/v1/chat/completions"
BODY = {"model": "gateway-model", "messages": [{"role": "user", "content": "hello"}]}
SSE = (
    'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
    'data: {"choices":[{"delta":{"content":"hello "}}]}\n\n'
    'data: {"choices":[{"delta":{"content":"world"},"finish_reason":"stop"}]}\n\n'
    'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":2}}\n\n'
    "data: [DONE]\n\n"
)


@pytest.fixture
def real(monkeypatch: pytest.MonkeyPatch):
    for k, v in {
        "MODE": "real",
        "API_KEYS": KEY,
        "PRIMARY_URL": "https://primary.example/v1",
        "PRIMARY_API_KEY": "fake-primary",
        "PRIMARY_MODEL": "remote-a",
        "FALLBACK_URL": "https://fallback.example/v1",
        "FALLBACK_API_KEY": "fake-fallback",
        "FALLBACK_MODEL": "remote-b",
    }.items():
        monkeypatch.setenv("GATEWAY_" + k, v)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_real_settings() -> None:
    with pytest.raises(ValidationError):
        Settings(mode="real")
    with pytest.raises(ValidationError):
        Settings(mode="real", api_keys=KEY)
    with pytest.raises(ValidationError):
        Settings(
            mode="real",
            api_keys=KEY,
            primary_url="http://insecure.example",
            primary_api_key="fake",
            primary_model="a",
        )


@respx.mock
def test_real_json_fallback_usage_and_cache(real) -> None:
    primary = respx.post(PRIMARY).mock(return_value=httpx.Response(503))
    fallback = respx.post(FALLBACK).mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "actual response"}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            },
        )
    )
    with TestClient(app) as client:
        assert (
            client.post(
                "/v1/chat/completions", json=BODY | {"model": "wrong"}, headers=HEADERS
            ).status_code
            == 400
        )
        first = client.post("/v1/chat/completions", json=BODY, headers=HEADERS)
        assert first.status_code == 200 and first.headers["X-Provider"] == "fallback"
        assert first.json()["usage"]["total_tokens"] == 15
        assert first.json()["choices"][0]["finish_reason"] == "length"
        assert first.headers["X-Usage-Estimated"] == "false"
        assert primary.call_count == fallback.call_count == 1
        assert json.loads(fallback.calls.last.request.content)["model"] == "remote-b"
        assert fallback.calls.last.request.headers["Authorization"] == "Bearer fake-fallback"
        second = client.post("/v1/chat/completions", json=BODY, headers=HEADERS)
        assert second.headers["X-Cache"] == "HIT"
        assert fallback.call_count == 1
        ledger = client.get("/v1/usage", headers=HEADERS).json()
        assert ledger["tokens"] == 30 and ledger["cache_hits"] == 1
        assert ledger["events"][0]["estimated"] is False
        assert client.get("/v1/status", headers=HEADERS).json()["mode"] == "real"


@respx.mock
def test_real_stream_and_terminal_usage(real) -> None:
    respx.post(PRIMARY).mock(return_value=httpx.Response(503))
    respx.post(FALLBACK).mock(
        return_value=httpx.Response(200, text=SSE, headers={"content-type": "text/event-stream"})
    )
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions", json=BODY | {"stream": True}, headers=HEADERS
        )
        assert response.headers["X-Provider"] == "fallback"
        assert "hello " in response.text and "world" in response.text and "[DONE]" in response.text
        ledger = client.get("/v1/usage", headers=HEADERS).json()
        assert ledger["tokens"] == 9 and not ledger["events"][0]["estimated"]
        hit = client.post("/v1/chat/completions", json=BODY, headers=HEADERS)
        assert (
            hit.headers["X-Cache"] == "HIT"
            and hit.json()["choices"][0]["message"]["content"] == "hello world"
        )


@respx.mock
def test_interrupted_stream_never_falls_back(real) -> None:
    respx.post(PRIMARY).mock(
        return_value=httpx.Response(
            200, text=SSE.split("data: [DONE]")[0], headers={"content-type": "text/event-stream"}
        )
    )
    fallback = respx.post(FALLBACK).mock(return_value=httpx.Response(200, text=SSE))
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions", json=BODY | {"stream": True}, headers=HEADERS
        )
        assert (
            response.status_code == 200
            and "interrupted" in response.text
            and "[DONE]" not in response.text
        )
        assert fallback.call_count == 0
        assert client.get("/v1/usage", headers=HEADERS).json()["requests"] == 0
        assert client.get("/v1/status", headers=HEADERS).json()["providers"][0]["inflight"] == 0


@respx.mock
def test_all_remote_down(real) -> None:
    respx.post(PRIMARY).mock(return_value=httpx.Response(500))
    respx.post(FALLBACK).mock(return_value=httpx.Response(502))
    with TestClient(app) as client:
        assert client.post("/v1/chat/completions", json=BODY, headers=HEADERS).status_code == 503


@pytest.mark.asyncio
async def test_stream_arrives_before_upstream_finishes() -> None:
    wait = asyncio.Event()
    closed = asyncio.Event()

    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n'
            await wait.wait()
            yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'

        async def aclose(self):
            closed.set()

    async def handler(request):
        return httpx.Response(
            200, stream=SlowStream(), headers={"content-type": "text/event-stream"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = RemoteProvider("primary", "https://primary.example/v1", "fake", "m", client)
        router = RemoteRouter([provider], 1, 1)
        lease = await router.open_stream(ChatRequest.model_validate(BODY))
        assert lease.first.text == "first" and not wait.is_set()
        with pytest.raises(ProviderError):
            await router.open_stream(ChatRequest.model_validate(BODY))
        await lease.close()
        assert closed.is_set() and router.inflight["primary"] == 0


def test_dashboard_auth_health() -> None:
    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert "Inference Gateway" in client.get("/").text
        assert client.get("/healthz").json()["status"] == "ok"
        assert client.get("/readyz").status_code == 200
        assert client.get("/v1/status").status_code == 401


@pytest.mark.asyncio
async def test_store_failures() -> None:
    class BrokenRedis:
        async def eval(self, *args):
            raise RedisConnectionError("private detail")

        async def ping(self):
            raise RedisConnectionError("private detail")

    state = State(Settings(namespace=uuid4().hex))
    state.redis = BrokenRedis()
    request = ChatRequest(model="m", messages=[Message(role="user", content="hi")])
    assert not await state.ready()
    with pytest.raises(StorageError):
        await state.check("t")
    with pytest.raises(StorageError):
        await state.get(request, "t")
    with pytest.raises(StorageError):
        await state.put(request, "t", "data")
