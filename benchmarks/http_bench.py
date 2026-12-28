"""Run actual HTTP requests against a fresh single-worker mock gateway per scenario."""

import argparse
import asyncio
import csv
import math
import os
import platform
import statistics
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import httpx


async def measure(source, scenario, count, clients, port):
    env = os.environ.copy() | {
        "GATEWAY_API_KEYS": "bench-key",
        "GATEWAY_MODE": "mock",
        "GATEWAY_NAMESPACE": "bench-" + uuid4().hex,
        "GATEWAY_REQUESTS_PER_MINUTE": "10" if scenario == "quota" else "100000",
        "GATEWAY_PRIMARY_FAILURE_RATE": "1" if scenario == "outage" else "0",
        "GATEWAY_PRIMARY_LATENCY_MS": "20",
        "GATEWAY_PROVIDER_MAX_INFLIGHT": "32",
    }
    process = await asyncio.create_subprocess_exec(
        *[
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--no-access-log",
        ],
        cwd=source,
        env=env,
        stdout=subprocess.DEVNULL,
    )
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            timeout=10,
            headers={"Authorization": "Bearer bench-key"},
            trust_env=False,
        ) as client:
            for _ in range(100):
                if process.returncode is not None:
                    raise RuntimeError("Gateway failed to start")
                try:
                    if (await client.get("/healthz")).status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                await asyncio.sleep(0.1)
            else:
                raise RuntimeError("Gateway not healthy")

            def body(i):
                return {
                    "model": "benchmark-model",
                    "messages": [{"role": "user", "content": f"request {i}"}],
                }

            if scenario == "warm":
                warm = await client.post("/v1/chat/completions", json=body(0))
                warm.raise_for_status()
            sem = asyncio.Semaphore(clients)

            async def send(i):
                async with sem:
                    start = time.perf_counter()
                    response = await client.post(
                        "/v1/chat/completions", json=body(0 if scenario == "warm" else i)
                    )
                    return (
                        (time.perf_counter() - start) * 1000,
                        response.status_code,
                        response.headers.get("X-Cache"),
                        response.headers.get("X-Provider"),
                    )

            started = time.perf_counter()
            records = await asyncio.gather(*(send(i) for i in range(count)))
            elapsed = time.perf_counter() - started
            latencies = sorted(r[0] for r in records)
            success = sum(r[1] == 200 for r in records)
            denied = sum(r[1] == 429 for r in records)
            hits = sum(r[2] == "HIT" for r in records)
            fallback = sum(r[3] == "mock-fallback" for r in records)
            if scenario == "quota":
                assert success >= 10 and denied > 0 and success + denied == count, records
            else:
                assert success == count, records
                assert hits == (count if scenario == "warm" else 0), records
                if scenario == "outage":
                    assert fallback == count, records
            return {
                "scenario": scenario,
                "clients": clients,
                "requests": count,
                "rps": round(count / elapsed, 2),
                "p50_ms": round(statistics.median(latencies), 2),
                "p99_ms": round(latencies[math.ceil(0.99 * count) - 1], 2),
                "success": success,
                "denied": denied,
                "cache_hits": hits,
                "fallback": fallback,
            }
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except TimeoutError:
                process.kill()
                await process.wait()


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path.cwd())
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--clients", type=int, nargs="+", default=[1, 8])
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--output", type=Path, default=Path("benchmarks/results.csv"))
    args = parser.parse_args()
    if args.requests <= 10 or not all(1 <= c <= 32 for c in args.clients):
        parser.error("Use >10 requests and 1–32 clients")
    rows = []
    for scenario in ("cold", "warm", "outage", "quota"):
        for clients in args.clients:
            row = await measure(args.source.resolve(), scenario, args.requests, clients, args.port)
            print(row, flush=True)
            rows.append(row)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print(f"Python {platform.python_version()}, {platform.platform()}, CPUs={os.cpu_count()}")


if __name__ == "__main__":
    asyncio.run(main())
