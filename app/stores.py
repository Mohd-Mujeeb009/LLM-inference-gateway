"""Async storage adapters. Redis scripts execute atomically on one primary."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, cast

import asyncpg  # type: ignore[import-untyped]
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from app.config import Settings
from app.core import SemanticCache, TokenBucketLimiter, UsageLedger
from app.schemas import ChatRequest

# Server time in milliseconds, refill and decrement in one transaction.
BUCKET = """
local now = redis.call('TIME')
local ms = tonumber(now[1])*1000 + math.floor(tonumber(now[2])/1000)
local cap = tonumber(ARGV[1])
local rate = cap/60000
local old = redis.call('HMGET', KEYS[1], 'tokens', 'at')
local tokens = tonumber(old[1]) or cap
local last = tonumber(old[2]) or ms
tokens = math.min(cap, tokens+math.max(0,ms-last)*rate)
local allowed = 0
local wait = 0
if tokens >= 1 then tokens=tokens-1; allowed=1
else wait=math.max(1,math.ceil((1-tokens)/rate/1000)) end
redis.call('HSET',KEYS[1],'tokens',tostring(tokens),'at',math.max(last,ms))
redis.call('PEXPIRE',KEYS[1],60000)
return {allowed, math.floor(tokens), wait}
"""
CACHE_GET = """
local value = redis.call('GET',KEYS[1])
if value then
 local now=redis.call('TIME')
 redis.call('ZADD',KEYS[2],tonumber(now[1])*1000000+tonumber(now[2]),KEYS[1])
else redis.call('ZREM',KEYS[2],KEYS[1]) end
return value
"""
CACHE_PUT = """
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
local now=redis.call('TIME')
redis.call('ZADD',KEYS[2],tonumber(now[1])*1000000+tonumber(now[2]),KEYS[1])
local excess=redis.call('ZCARD',KEYS[2])-tonumber(ARGV[3])
if excess>0 then
 local keys=redis.call('ZRANGE',KEYS[2],0,excess-1)
 for _,key in ipairs(keys) do redis.call('DEL',key); redis.call('ZREM',KEYS[2],key) end
end
"""
SCHEMA = """
CREATE TABLE IF NOT EXISTS gateway_usage_v2 (
 id BIGSERIAL PRIMARY KEY, namespace TEXT NOT NULL, tenant TEXT NOT NULL,
 at BIGINT NOT NULL, model TEXT NOT NULL, provider TEXT NOT NULL,
 prompt_tokens INT NOT NULL, completion_tokens INT NOT NULL,
 cached BOOLEAN NOT NULL, estimated BOOLEAN NOT NULL
);
CREATE INDEX IF NOT EXISTS gateway_usage_v2_tenant_idx
ON gateway_usage_v2(namespace, tenant, id DESC);
"""


class StorageError(RuntimeError):
    pass


class State:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.local_limiter = TokenBucketLimiter(settings.requests_per_minute)
        self.local_cache = SemanticCache(settings.cache_ttl_seconds, settings.cache_max_entries)
        self.local_usage = UsageLedger()
        self.redis: Any = None
        self.pool: Any = None

    async def start(self) -> None:
        try:
            if self.settings.redis_url:
                self.redis = Redis.from_url(
                    self.settings.redis_url.get_secret_value(),
                    decode_responses=True,
                    socket_connect_timeout=2,
                    socket_timeout=2,
                    retry=Retry(NoBackoff(), 0),
                )
                await self.redis.ping()
            if self.settings.database_url:
                self.pool = await asyncpg.create_pool(
                    self.settings.database_url.get_secret_value(),
                    min_size=1,
                    max_size=5,
                    command_timeout=5,
                )
                # Serialize schema initialization across replicas.
                async with self.pool.acquire() as conn, conn.transaction():
                    await conn.execute("SELECT pg_advisory_xact_lock(731004281)")
                    await conn.execute(SCHEMA)
        except Exception as exc:
            await self.close()
            raise StorageError("storage initialization failed") from exc

    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()
        if self.redis is not None:
            await self.redis.aclose()

    async def ready(self) -> bool:
        try:
            if self.redis is not None:
                await self.redis.ping()
            if self.pool is not None:
                await self.pool.fetchval("SELECT 1")
            return True
        except (RedisError, asyncpg.PostgresError, OSError, TimeoutError):
            return False

    async def check(self, tenant: str) -> tuple[bool, int, int]:
        if self.redis is None:
            return await self.local_limiter.check(tenant)
        try:
            key = f"{self.settings.namespace}:quota:{self.settings.requests_per_minute}:{tenant}"
            allowed, remaining, wait = await self.redis.eval(
                BUCKET, 1, key, self.settings.requests_per_minute
            )
            return bool(allowed), int(remaining), int(wait)
        except RedisError as exc:
            raise StorageError("quota unavailable") from exc

    def cache_keys(self, body: ChatRequest, tenant: str) -> tuple[str, str]:
        config = [
            self.settings.mode,
            self.settings.primary_url,
            self.settings.primary_model,
            self.settings.fallback_url,
            self.settings.fallback_model,
        ]
        fingerprint = hashlib.sha256(json.dumps(config).encode()).hexdigest()[:16]
        prefix = f"{self.settings.namespace}:cache:{fingerprint}"
        return f"{prefix}:{SemanticCache.key(body, tenant)}", f"{prefix}:lru"

    async def get(self, body: ChatRequest, tenant: str) -> str | None:
        if body.temperature > 0.3:
            return None
        if self.redis is None:
            return self.local_cache.get(body, tenant)
        try:
            return cast(
                str | None, await self.redis.eval(CACHE_GET, 2, *self.cache_keys(body, tenant))
            )
        except RedisError as exc:
            raise StorageError("cache unavailable") from exc

    async def put(self, body: ChatRequest, tenant: str, value: str) -> None:
        if body.temperature > 0.3 or len(value.encode()) > 262144:
            return
        if self.redis is None:
            self.local_cache.put(body, value, tenant)
            return
        try:
            await self.redis.eval(
                CACHE_PUT,
                2,
                *self.cache_keys(body, tenant),
                value,
                self.settings.cache_ttl_seconds,
                self.settings.cache_max_entries,
            )
        except RedisError as exc:
            raise StorageError("cache unavailable") from exc

    async def add(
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
        if self.pool is None:
            self.local_usage.add(
                tenant=tenant,
                model=model,
                provider=provider,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cached=cached,
                estimated=estimated,
            )
            return
        try:
            await self.pool.execute(
                """INSERT INTO gateway_usage_v2(namespace,tenant,at,model,provider,prompt_tokens,
                completion_tokens,cached,estimated) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)""",
                self.settings.namespace,
                tenant,
                int(time.time()),
                model,
                provider,
                prompt_tokens,
                completion_tokens,
                cached,
                estimated,
            )
        except (asyncpg.PostgresError, OSError, TimeoutError) as exc:
            raise StorageError("usage unavailable") from exc

    async def summary(self, tenant: str) -> dict[str, object]:
        if self.pool is None:
            return self.local_usage.summary(tenant)
        try:
            async with (
                self.pool.acquire() as conn,
                conn.transaction(isolation="repeatable_read", readonly=True),
            ):
                totals = await conn.fetchrow(
                    """SELECT count(*) AS requests, coalesce(sum(prompt_tokens::bigint+
                    completion_tokens),0) AS tokens, count(*) FILTER (WHERE cached) AS cache_hits
                    FROM gateway_usage_v2 WHERE namespace=$1 AND tenant=$2""",
                    self.settings.namespace,
                    tenant,
                )
                rows = await conn.fetch(
                    """SELECT at,model,provider,prompt_tokens,completion_tokens,
                    prompt_tokens::bigint+completion_tokens AS total_tokens,cached,estimated
                    FROM gateway_usage_v2 WHERE namespace=$1 AND tenant=$2
                    ORDER BY id DESC LIMIT 100""",
                    self.settings.namespace,
                    tenant,
                )
            return {
                "requests": int(totals["requests"]),
                "tokens": int(totals["tokens"]),
                "cache_hits": int(totals["cache_hits"]),
                "events": [dict(row) for row in rows],
            }
        except (asyncpg.PostgresError, OSError, TimeoutError) as exc:
            raise StorageError("usage unavailable") from exc
