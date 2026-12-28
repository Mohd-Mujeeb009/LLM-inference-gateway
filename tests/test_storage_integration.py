"""Run against real Redis and PostgreSQL; CI supplies both URLs."""

import asyncio
import os
from uuid import uuid4

import pytest

from app.config import Settings
from app.schemas import ChatRequest
from app.stores import State

REDIS = os.getenv("TEST_REDIS_URL")
DB = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not REDIS or not DB, reason="real storage URLs required")


@pytest.mark.asyncio
async def test_shared_quota_cache_and_persistent_usage() -> None:
    settings = Settings(
        redis_url=REDIS,
        database_url=DB,
        namespace=uuid4().hex,
        requests_per_minute=5,
        cache_max_entries=2,
        cache_ttl_seconds=1,
    )
    a, b = State(settings), State(settings)
    await asyncio.gather(a.start(), b.start())
    try:
        assert await a.ready() and await b.ready()
        results = await asyncio.gather(*((a if i % 2 else b).check("tenant-a") for i in range(30)))
        assert sum(allowed for allowed, _, _ in results) == 5
        assert (await b.check("tenant-b"))[0]
        body = ChatRequest.model_validate(
            {"model": "m", "messages": [{"role": "user", "content": "a"}]}
        )

        def prompt(text):
            return body.model_copy(
                update={"messages": [body.messages[0].model_copy(update={"content": text})]}
            )

        await a.put(body, "tenant-a", "answer")
        assert await b.get(body, "tenant-a") == "answer"
        assert await b.get(body, "tenant-b") is None
        await b.put(prompt("b"), "tenant-a", "b")
        await asyncio.sleep(0.01)
        await a.get(body, "tenant-a")
        await asyncio.sleep(0.01)
        await b.put(prompt("c"), "tenant-a", "c")
        assert await a.get(prompt("b"), "tenant-a") is None
        assert await b.get(body, "tenant-a") == "answer"
        await asyncio.sleep(1.1)
        assert await b.get(body, "tenant-a") is None
        await a.add(
            tenant="tenant-a",
            model="m",
            provider="primary",
            prompt_tokens=7,
            completion_tokens=3,
            cached=False,
            estimated=False,
        )
        await b.add(
            tenant="tenant-b",
            model="m",
            provider="cache",
            prompt_tokens=1,
            completion_tokens=1,
            cached=True,
        )
        assert (await b.summary("tenant-a"))["tokens"] == 10
        assert (await a.summary("tenant-b"))["tokens"] == 2
    finally:
        await asyncio.gather(a.close(), b.close())
    restarted = State(settings)
    await restarted.start()
    try:
        assert (await restarted.summary("tenant-a"))["requests"] == 1
    finally:
        # Only remove this test namespace.
        await restarted.pool.execute(
            "DELETE FROM gateway_usage_v2 WHERE namespace=$1", settings.namespace
        )
        await restarted.close()


@pytest.mark.asyncio
async def test_two_http_replicas_share_quota_and_usage() -> None:
    import sys

    import httpx

    namespace = uuid4().hex
    env = os.environ.copy() | {
        "GATEWAY_MODE": "mock",
        "GATEWAY_API_KEYS": "integration-key,other-key",
        "GATEWAY_REDIS_URL": REDIS or "",
        "GATEWAY_DATABASE_URL": DB or "",
        "GATEWAY_NAMESPACE": namespace,
        "GATEWAY_REQUESTS_PER_MINUTE": "5",
    }
    processes = []
    try:
        for port in (18766, 18767):
            processes.append(
                await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--no-access-log",
                    env=env,
                )
            )
        async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
            urls = ["http://127.0.0.1:18766", "http://127.0.0.1:18767"]
            for url in urls:
                for _ in range(100):
                    try:
                        if (await client.get(url + "/readyz")).status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(0.1)
                else:
                    pytest.fail("replica did not start")
            body = {"model": "m", "messages": [{"role": "user", "content": "shared"}]}
            headers = {"Authorization": "Bearer integration-key"}

            async def send(url):
                return await client.post(url + "/v1/chat/completions", json=body, headers=headers)

            first = await send(urls[0])
            second = await send(urls[1])
            assert first.headers["X-Cache"] == "MISS" and second.headers["X-Cache"] == "HIT"
            replies = await asyncio.gather(*(send(urls[i % 2]) for i in range(12)))
            assert sum(r.status_code == 200 for r in replies) == 3
            assert sum(r.status_code == 429 for r in replies) == 9
            report = await client.get(urls[1] + "/v1/usage", headers=headers)
            assert report.json()["requests"] == 5 and report.json()["cache_hits"] == 4
            assert (
                await client.get(
                    urls[0] + "/v1/usage", headers={"Authorization": "Bearer other-key"}
                )
            ).json()["requests"] == 0
    finally:
        for p in processes:
            if p.returncode is None:
                p.terminate()
        for p in processes:
            await p.wait()
        state = State(Settings(redis_url=REDIS, database_url=DB, namespace=namespace))
        await state.start()
        try:
            await state.pool.execute("DELETE FROM gateway_usage_v2 WHERE namespace=$1", namespace)
        finally:
            await state.close()
