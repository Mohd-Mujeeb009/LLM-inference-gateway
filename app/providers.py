"""OpenAI-style HTTPS adapter; credentials remain server-side, never in error bodies."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Literal

import httpx
from pydantic import BaseModel, Field, ValidationError

from app.config import Settings
from app.core import CircuitBreaker, Permit, ProviderError, Router
from app.schemas import ChatRequest


class TokenUsage(BaseModel):
    prompt_tokens: int = Field(ge=0, le=2_147_483_647)
    completion_tokens: int = Field(ge=0, le=2_147_483_647)


class Completion(BaseModel):
    text: str = Field(max_length=131072)
    finish: str = "stop"
    usage: TokenUsage | None = None


@dataclass
class Part:
    text: str = ""
    finish: str | None = None
    usage: TokenUsage | None = None
    done: bool = False


class RemoteProvider:
    def __init__(
        self,
        name: str,
        base_url: str,
        key: str,
        model: str,
        client: httpx.AsyncClient,
        stream_usage: bool = True,
    ) -> None:
        self.name, self.url, self.key, self.model = (
            name,
            base_url.rstrip("/") + "/chat/completions",
            key,
            model,
        )
        self.client = client
        self.stream_usage = stream_usage

    def payload(self, request: ChatRequest, stream: bool) -> dict[str, object]:
        body = request.model_dump(exclude_none=True)
        body.update(model=self.model, stream=stream)
        if stream and self.stream_usage:
            body["stream_options"] = {"include_usage": True}
        return body

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.key}"}

    async def complete(self, request: ChatRequest) -> str:
        try:
            async with self.client.stream(
                "POST", self.url, json=self.payload(request, False), headers=self.headers()
            ) as response:
                response.raise_for_status()
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 1048576:
                        raise ProviderError("upstream response too large")
                data = json.loads(raw)
                choice = data["choices"][0]
                result = Completion(
                    text=choice["message"]["content"],
                    finish=choice.get("finish_reason") or "stop",
                    usage=data.get("usage"),
                )
                return result.model_dump_json()
        except (httpx.HTTPError, ValueError, KeyError, TypeError, IndexError) as exc:
            raise ProviderError("upstream completion failed") from exc

    async def stream(self, request: ChatRequest) -> AsyncGenerator[Part, None]:
        try:
            async with self.client.stream(
                "POST", self.url, json=self.payload(request, True), headers=self.headers()
            ) as response:
                response.raise_for_status()
                if "text/event-stream" not in response.headers.get("content-type", "").lower():
                    raise ProviderError("upstream did not return SSE")
                # Parse SSE events (including multiline data and comments).
                lines: list[str] = []
                size = 0
                async for line in response.aiter_lines():
                    if len(line) > 262144:
                        raise ProviderError("upstream event too large")
                    if line.startswith("data:"):
                        value = line[5:].lstrip(" ")
                        size += len(value)
                        if size > 262144:
                            raise ProviderError("upstream event too large")
                        lines.append(value)
                    elif line == "" and lines:
                        value = "\n".join(lines)
                        lines, size = [], 0
                        if value == "[DONE]":
                            yield Part(done=True)
                            return
                        data = json.loads(value)
                        if "error" in data:
                            raise ProviderError("upstream stream failed")
                        usage = (
                            TokenUsage.model_validate(data["usage"]) if data.get("usage") else None
                        )
                        choices = data.get("choices", [])
                        if choices:
                            choice = choices[0]
                            content = choice.get("delta", {}).get("content") or ""
                            if not isinstance(content, str):
                                raise ProviderError("unsupported upstream content")
                            finish = choice.get("finish_reason")
                            if finish is not None and (
                                not isinstance(finish, str) or len(finish) > 100
                            ):
                                raise ProviderError("invalid finish reason")
                            yield Part(text=content, finish=finish, usage=usage)
                        elif usage:
                            yield Part(usage=usage)
                raise ProviderError("upstream stream ended without DONE")
        except (
            httpx.HTTPError,
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            AttributeError,
        ) as exc:
            raise ProviderError("upstream stream failed") from exc


@dataclass
class StreamLease:
    provider: str
    fallback: bool
    iterator: AsyncGenerator[Part, None]
    first: Part
    deadline: float
    breaker: CircuitBreaker
    permit: Permit
    inflight: dict[str, int]
    closed: bool = False

    async def next(self) -> Part:
        async with asyncio.timeout(max(0, self.deadline - time.monotonic())):
            return await anext(self.iterator)

    async def close(
        self, outcome: Literal["success", "failure", "cancelled"] = "cancelled"
    ) -> None:
        if not self.closed:
            self.closed = True
            try:
                await self.iterator.aclose()
            finally:
                self.inflight[self.provider] -= 1
                self.breaker.finish(self.permit, outcome)


class RemoteRouter(Router):
    def __init__(self, providers: list[RemoteProvider], timeout: float, capacity: int) -> None:
        super().__init__(list(providers), timeout, capacity)
        self.remote_providers = providers

    async def open_stream(self, request: ChatRequest) -> StreamLease:
        for index, provider in enumerate(self.remote_providers):
            if self.inflight[provider.name] >= self.max_inflight:
                continue
            breaker = self.breakers[provider.name]
            permit = breaker.acquire()
            if permit is None:
                continue
            self.inflight[provider.name] += 1
            iterator = provider.stream(request)
            deadline = time.monotonic() + self.timeout_seconds
            outcome: Literal["success", "failure", "cancelled"] = "cancelled"
            transferred = False
            try:
                async with asyncio.timeout(self.timeout_seconds):
                    first = await anext(iterator)
                transferred = True
                return StreamLease(
                    provider.name,
                    index > 0,
                    iterator,
                    first,
                    deadline,
                    breaker,
                    permit,
                    self.inflight,
                )
            except (ProviderError, TimeoutError, StopAsyncIteration):
                outcome = "failure"
            finally:
                if not transferred:
                    try:
                        await iterator.aclose()
                    finally:
                        self.inflight[provider.name] -= 1
                        breaker.finish(permit, outcome)
        raise ProviderError("all providers unavailable or busy")


def build_remote(settings: Settings, client: httpx.AsyncClient) -> RemoteRouter:
    providers = []
    for name, url, key, model in (
        ("primary", settings.primary_url, settings.primary_api_key, settings.primary_model),
        ("fallback", settings.fallback_url, settings.fallback_api_key, settings.fallback_model),
    ):
        if url and key and model:
            providers.append(
                RemoteProvider(
                    name, url, key.get_secret_value(), model, client, settings.stream_usage
                )
            )
    return RemoteRouter(
        providers, settings.provider_timeout_seconds, settings.provider_max_inflight
    )


def decode_completion(raw: str) -> Completion:
    try:
        return Completion.model_validate_json(raw)
    except ValidationError as exc:
        raise ProviderError("invalid upstream response") from exc
