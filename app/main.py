from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal, cast

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from starlette.background import BackgroundTask

from app.config import Settings, get_settings
from app.core import MockProvider, ProviderError, Router
from app.providers import (
    Completion,
    RemoteRouter,
    StreamLease,
    TokenUsage,
    build_remote,
    decode_completion,
)
from app.schemas import ChatRequest, ChatResponse, Choice, ChoiceMessage, Usage
from app.stores import State, StorageError

REQUESTS = Counter("gateway_requests_total", "Gateway chat outcomes", ["provider", "status"])
LATENCY = Histogram("gateway_request_latency_seconds", "Request latency", ["provider"])
CACHE_HITS = Counter("gateway_cache_hits_total", "Cache hits")
CACHE_MISSES = Counter("gateway_cache_misses_total", "Cache misses")
FALLBACKS = Counter("gateway_fallbacks_total", "Provider fallbacks", ["source", "destination"])
STORAGE_ERRORS = Counter("gateway_storage_errors_total", "Storage operation failures")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    state = State(settings)
    await state.start()
    try:
        async with httpx.AsyncClient(
            timeout=settings.provider_timeout_seconds, follow_redirects=False, trust_env=False
        ) as client:
            if settings.mode == "real":
                router: Router = build_remote(settings, client)
            else:
                router = Router(
                    [
                        MockProvider(
                            "mock-primary",
                            settings.primary_latency_ms,
                            settings.primary_failure_rate,
                        ),
                        MockProvider("mock-fallback", 10, 0),
                    ],
                    settings.provider_timeout_seconds,
                    settings.provider_max_inflight,
                )
            app.state.router = router
            app.state.storage = state
            app.state.settings = settings
            yield
    finally:
        await state.close()


app = FastAPI(title="LLM Inference Gateway", version="2.0.0", lifespan=lifespan)
bearer = HTTPBearer(auto_error=False)


@app.exception_handler(StorageError)
async def storage_error(request: Request, exc: StorageError) -> JSONResponse:
    STORAGE_ERRORS.inc()
    return JSONResponse({"error": {"message": "storage temporarily unavailable"}}, 503)


@app.middleware("http")
async def request_id(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    rid = request.headers.get("X-Request-ID", str(uuid.uuid4()))[:128]
    response = await call_next(request)
    response.headers["X-Request-ID"] = rid
    return response


async def authorize(
    settings: Annotated[Settings, Depends(get_settings)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> str:
    headers = {"WWW-Authenticate": "Bearer"}
    if credentials is None:
        raise HTTPException(401, "missing bearer token", headers=headers)
    key = credentials.credentials
    if key not in settings.valid_api_keys:
        raise HTTPException(401, "invalid API key", headers=headers)
    return hashlib.sha256(key.encode()).hexdigest()


def token_count(text: str) -> int:
    return max(1, len(text.split()))


def response_payload(request: ChatRequest, result: Completion) -> ChatResponse:
    prompt = (
        result.usage.prompt_tokens
        if result.usage
        else sum(token_count(m.content) for m in request.messages)
    )
    completion = result.usage.completion_tokens if result.usage else token_count(result.text)
    return ChatResponse(
        id=f"chatcmpl-{uuid.uuid4().hex}",
        created=int(time.time()),
        model=request.model,
        choices=[Choice(message=ChoiceMessage(content=result.text), finish_reason=result.finish)],
        usage=Usage(
            prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion
        ),
    )


def event(payload: ChatResponse, delta: dict[str, str], finish: str | None = None) -> str:
    chunk = {
        "id": payload.id,
        "object": "chat.completion.chunk",
        "created": payload.created,
        "model": payload.model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(chunk)}\n\n"


async def stream_payload(payload: ChatResponse) -> AsyncIterator[str]:
    content = payload.choices[0].message.content
    yield event(payload, {"role": "assistant"})
    for i in range(0, len(content), 16):
        yield event(payload, {"content": content[i : i + 16]})
    yield event(payload, {}, payload.choices[0].finish_reason)
    yield "data: [DONE]\n\n"


async def record(
    state: State, key: str, body: ChatRequest, result: Completion, provider: str, cached: bool
) -> ChatResponse:
    payload = response_payload(body, result)
    await state.add(
        tenant=key,
        model=body.model,
        provider=provider,
        prompt_tokens=payload.usage.prompt_tokens,
        completion_tokens=payload.usage.completion_tokens,
        cached=cached,
        estimated=result.usage is None,
    )
    return payload


async def live_stream(
    lease: StreamLease, state: State, key: str, body: ChatRequest, started: float
) -> AsyncIterator[str]:
    payload = response_payload(body, Completion(text=""))
    chunks: list[str] = []
    size = 0
    usage: TokenUsage | None = None
    finish: str | None = None
    outcome: Literal["success", "failure", "cancelled"] = "cancelled"
    try:
        yield event(payload, {"role": "assistant"})
        part = lease.first
        while not part.done:
            if part.text:
                size += len(part.text)
                if size > 131072:
                    raise ProviderError("upstream response too large")
                chunks.append(part.text)
                yield event(payload, {"content": part.text})
            if part.finish:
                finish = part.finish
            if part.usage is not None:
                usage = part.usage
            part = await lease.next()
        if finish is None:
            raise ProviderError("upstream stream missing finish reason")
        outcome = "success"
        result = Completion(text="".join(chunks), finish=finish, usage=usage)
        await record(state, key, body, result, lease.provider, False)
        await state.put(body, key, result.model_dump_json())
        REQUESTS.labels(lease.provider, "200").inc()
        LATENCY.labels(lease.provider).observe(time.perf_counter() - started)
        yield event(payload, {}, result.finish)
        yield "data: [DONE]\n\n"
    except (ProviderError, TimeoutError, StopAsyncIteration):
        outcome = "failure"
        REQUESTS.labels(lease.provider, "stream_error").inc()
        yield 'data: {"error":{"message":"upstream stream interrupted"}}\n\n'
    except StorageError:
        STORAGE_ERRORS.inc()
        REQUESTS.labels(lease.provider, "stream_error").inc()
        yield 'data: {"error":{"message":"usage or cache storage unavailable"}}\n\n'
    finally:
        await lease.close(outcome)


@app.post("/v1/chat/completions")
async def chat(
    body: ChatRequest, request: Request, key: Annotated[str, Depends(authorize)]
) -> Response:
    state = cast(State, request.app.state.storage)
    router = cast(Router, request.app.state.router)
    settings = state.settings
    if settings.mode == "real" and body.model != settings.real_model:
        raise HTTPException(400, "unknown model alias")
    allowed, remaining, retry_after = await state.check(key)
    if not allowed:
        REQUESTS.labels("none", "429").inc()
        return JSONResponse(
            {"error": {"message": "rate limit exceeded", "type": "rate_limit_error"}},
            429,
            headers={"Retry-After": str(retry_after), "X-RateLimit-Remaining": "0"},
        )
    headers = {"X-RateLimit-Remaining": str(remaining)}
    cached = await state.get(body, key)
    if cached is not None:
        result = decode_completion(cached)
        provider = "cache"
        CACHE_HITS.inc()
    else:
        CACHE_MISSES.inc()
        started = time.perf_counter()
        try:
            if body.stream and isinstance(router, RemoteRouter):
                lease = await router.open_stream(body)
                if lease.fallback:
                    FALLBACKS.labels(router.providers[0].name, lease.provider).inc()
                return StreamingResponse(
                    live_stream(lease, state, key, body, started),
                    media_type="text/event-stream",
                    headers=headers
                    | {
                        "X-Provider": lease.provider,
                        "X-Cache": "MISS",
                        "X-Accel-Buffering": "no",
                        "Cache-Control": "no-store",
                    },
                    background=BackgroundTask(lease.close),
                )
            raw, provider, fallback = await router.complete(body)
            result = decode_completion(raw) if settings.mode == "real" else Completion(text=raw)
        except ProviderError as exc:
            REQUESTS.labels("none", "503").inc()
            raise HTTPException(503, "all providers unavailable or busy") from exc
        LATENCY.labels(provider).observe(time.perf_counter() - started)
        if fallback:
            FALLBACKS.labels(router.providers[0].name, provider).inc()
    payload = await record(state, key, body, result, provider, cached is not None)
    if cached is None:
        await state.put(body, key, result.model_dump_json())
    REQUESTS.labels(provider, "200").inc()
    headers |= {
        "X-Provider": provider,
        "X-Cache": "HIT" if cached is not None else "MISS",
        "X-Usage-Estimated": str(result.usage is None).lower(),
    }
    if body.stream:
        return StreamingResponse(
            stream_payload(payload), media_type="text/event-stream", headers=headers
        )
    return JSONResponse(payload.model_dump(), headers=headers)


@app.get("/v1/usage")
async def usage(request: Request, key: Annotated[str, Depends(authorize)]) -> dict[str, object]:
    return await cast(State, request.app.state.storage).summary(key)


@app.get("/v1/status")
async def status(request: Request, _: Annotated[str, Depends(authorize)]) -> dict[str, object]:
    state = cast(State, request.app.state.storage)
    router = cast(Router, request.app.state.router)
    return {
        "mode": state.settings.mode,
        "model": state.settings.real_model if state.settings.mode == "real" else "demo",
        "cache": "redis" if state.redis is not None else "memory",
        "usage": "postgres" if state.pool is not None else "memory",
        "ready": await state.ready(),
        "providers": [
            {
                "name": p.name,
                "breaker": router.breakers[p.name].state.value,
                "inflight": router.inflight[p.name],
                "capacity": router.max_inflight,
            }
            for p in router.providers
        ],
    }


@app.get("/healthz")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
async def ready(request: Request) -> Response:
    healthy = await cast(State, request.app.state.storage).ready()
    return JSONResponse({"status": "ready" if healthy else "unavailable"}, 200 if healthy else 503)


@app.get("/metrics")
async def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/", include_in_schema=False)
async def dashboard() -> FileResponse:
    return FileResponse(
        Path(__file__).parent / "dashboard.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
