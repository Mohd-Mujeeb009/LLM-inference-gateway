from __future__ import annotations

import asyncio
import hashlib
import json
import math
import random
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from enum import Enum
from typing import Literal, Protocol, TypedDict

from app.schemas import ChatRequest


class ProviderError(RuntimeError):
    pass


class UsageEvent(TypedDict):
    at: int
    model: str
    provider: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached: bool
    estimated: bool


class Provider(Protocol):
    name: str

    async def complete(self, request: ChatRequest) -> str: ...


class MockProvider:
    def __init__(self, name: str, latency_ms: int = 20, failure_rate: float = 0.0) -> None:
        self.name = name
        self.latency_ms = latency_ms
        self.failure_rate = failure_rate

    async def complete(self, request: ChatRequest) -> str:
        await asyncio.sleep(self.latency_ms / 1000)
        if random.random() < self.failure_rate:
            raise ProviderError(f"{self.name} temporarily unavailable")
        prompt = request.messages[-1].content
        answer = f"[{self.name}] {prompt}"
        if request.max_tokens is not None:
            return " ".join(answer.split()[: request.max_tokens])
        return answer


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(frozen=True)
class Permit:
    generation: int
    probe: bool


class CircuitBreaker:
    """All transitions are synchronous on a single asyncio event loop."""

    def __init__(self, threshold: int = 3, recovery_seconds: float = 10) -> None:
        self.threshold = threshold
        self.recovery_seconds = recovery_seconds
        self.failures = 0
        self.opened_at = 0.0
        self.state = CircuitState.CLOSED
        self._generation = 0

    def acquire(self) -> Permit | None:
        if self.state is CircuitState.OPEN:
            if time.monotonic() - self.opened_at < self.recovery_seconds:
                return None
            self.state = CircuitState.HALF_OPEN
            return Permit(self._generation, True)
        if self.state is CircuitState.HALF_OPEN:
            return None
        return Permit(self._generation, False)

    def _open(self) -> None:
        self.state, self.opened_at = CircuitState.OPEN, time.monotonic()
        self._generation += 1

    def finish(self, permit: Permit, outcome: Literal["success", "failure", "cancelled"]) -> None:
        # Ignore stale completions from requests admitted before a state change.
        if permit.generation != self._generation:
            return
        if outcome == "success":
            if permit.probe:
                self._generation += 1
            self.state, self.failures = CircuitState.CLOSED, 0
        elif outcome == "failure":
            self.failures += 1
            if permit.probe or self.failures >= self.threshold:
                self._open()
        elif permit.probe:
            self._open()


class Router:
    def __init__(
        self,
        providers: list[Provider],
        timeout_seconds: float = 10.0,
        max_inflight: int = 32,
    ) -> None:
        self.providers = providers
        self.timeout_seconds = timeout_seconds
        self.max_inflight = max_inflight
        self.breakers = {provider.name: CircuitBreaker() for provider in providers}
        self.inflight = {provider.name: 0 for provider in providers}

    async def complete(self, request: ChatRequest) -> tuple[str, str, bool]:
        last_error: Exception | None = None
        for index, provider in enumerate(self.providers):
            # No unbounded waiting queue; a saturated provider is skipped.
            if self.inflight[provider.name] >= self.max_inflight:
                continue
            breaker = self.breakers[provider.name]
            permit = breaker.acquire()
            if permit is None:
                continue
            self.inflight[provider.name] += 1
            outcome: Literal["success", "failure", "cancelled"] = "cancelled"
            try:
                async with asyncio.timeout(self.timeout_seconds):
                    answer = await provider.complete(request)
                outcome = "success"
                return answer, provider.name, index > 0
            except (ProviderError, TimeoutError) as error:
                last_error = error
                outcome = "failure"
            finally:
                self.inflight[provider.name] -= 1
                breaker.finish(permit, outcome)
        raise ProviderError("all providers unavailable or busy") from last_error


@dataclass
class Bucket:
    tokens: float
    updated: float


class TokenBucketLimiter:
    def __init__(self, capacity: int, period_seconds: float = 60) -> None:
        self.capacity = capacity
        self.refill_rate = capacity / period_seconds
        self._buckets: dict[str, Bucket] = {}
        self._lock = asyncio.Lock()

    async def check(self, key: str) -> tuple[bool, int, int]:
        async with self._lock:
            now = time.monotonic()
            bucket = self._buckets.setdefault(key, Bucket(float(self.capacity), now))
            bucket.tokens = min(
                self.capacity, bucket.tokens + (now - bucket.updated) * self.refill_rate
            )
            bucket.updated = now
            allowed = bucket.tokens >= 1
            if allowed:
                bucket.tokens -= 1
            wait = 0 if allowed else max(1, math.ceil((1 - bucket.tokens) / self.refill_rate))
            return allowed, int(bucket.tokens), wait


class SemanticCache:
    """Bounded exact-match TTL/LRU cache (not semantic similarity)."""

    def __init__(self, ttl_seconds: int, max_entries: int = 1024) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._entries: OrderedDict[str, tuple[float, str]] = OrderedDict()

    @staticmethod
    def key(request: ChatRequest, tenant: str = "") -> str:
        payload = request.model_dump(exclude={"stream"})
        serialized = json.dumps([tenant, payload], sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(serialized.encode()).hexdigest()

    def get(self, request: ChatRequest, tenant: str = "") -> str | None:
        if request.temperature > 0.3:
            return None
        key = self.key(request, tenant)
        entry = self._entries.get(key)
        if not entry:
            return None
        if entry[0] <= time.monotonic():
            self._entries.pop(key)
            return None
        self._entries.move_to_end(key)
        return entry[1]

    def put(self, request: ChatRequest, value: str, tenant: str = "") -> None:
        if request.temperature <= 0.3:
            key = self.key(request, tenant)
            self._entries[key] = (time.monotonic() + self.ttl_seconds, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)


class UsageLedger:
    def __init__(self) -> None:
        self.events: deque[tuple[str, UsageEvent]] = deque(maxlen=10_000)

    def add(
        self,
        *,
        tenant: str,
        model: str,
        provider: str,
        prompt_tokens: int,
        completion_tokens: int,
        cached: bool,
        estimated: bool = True,
    ) -> None:
        event: UsageEvent = {
            "at": int(time.time()),
            "model": model,
            "provider": provider,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "cached": cached,
            "estimated": estimated,
        }
        self.events.append((tenant, event))

    def summary(self, tenant: str) -> dict[str, object]:
        events = [event for owner, event in self.events if owner == tenant]
        return {
            "requests": len(events),
            "tokens": sum(e["total_tokens"] for e in events),
            "cache_hits": sum(e["cached"] for e in events),
            "events": events,
        }
