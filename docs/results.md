# Measured HTTP load-test results

## Historical v1 comparison

Measured 26 December 2026 in a local sandbox (not a production server).
Single Uvicorn worker, loopback HTTP with reused httpx connections, Python
3.12.16, FastAPI 0.141.1, Uvicorn 0.52.1, httpx 0.28.1. Guest reported 9
logical CPUs (AMD EPYC 9V74) and roughly 9.7 GiB RAM; effective resource limits
and contention not independently measured. Mock primary waits 20 ms; fallback
waits 10 ms. Each profile runs in a fresh process. 200 requests per row,
one run per case. Warm cache gets one unmeasured priming request. Requests are
unique except warm cache. The original main snapshot is
0248ae32f01b873ec4f8c24b5554fd614e50cc8f. Both versions use the same benchmark.

| Scenario | Clients | Before RPS | After RPS | Before p50 (ms) | After p50 (ms) | Before p99 (ms) | After p99 (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|
| Cold | 1 | 43.44 | 43.25 | 22.88 | 22.80 | 25.51 | 28.57 |
| Cold | 8 | 309.82 | 328.79 | 23.83 | 23.14 | 55.40 | 33.77 |
| Warm | 1 | 592.49 | 615.64 | 1.55 | 1.53 | 3.45 | 2.62 |
| Warm | 8 | 629.67 | 630.71 | 9.35 | 11.00 | 47.52 | 30.60 |
| Primary down | 1 | 76.84 | 75.44 | 12.35 | 12.55 | 43.92 | 33.42 |
| Primary down | 8 | 457.62 | 497.10 | 14.70 | 14.00 | 56.44 | 42.69 |
| Quota | 1 | 369.87 | 347.55 | 1.53 | 1.61 | 23.84 | 23.00 |
| Quota | 8 | 552.33 | 496.91 | 10.90 | 14.35 | 34.65 | 34.52 |

Both versions: 200/200 HTTP 200 for every cold, warm and outage case;
200/200 warm hits; 200/200 outage fallback responses; 10 HTTP 200 and
190 expected HTTP 429 for each quota case. No unexpected HTTP status.
Quota RPS counts rejected requests too, not inference throughput.

Measured throughput and latency fluctuate across these short sandbox runs.
An earlier intermediate revision showed lower warm throughput; the final
revision is close to baseline at eight clients. No general performance gain
is claimed. The improvements primarily protect correctness, bounded memory
and failure isolation. After improvement, warm cache reduces single-client
median latency from 22.80 ms (cold) to 1.53 ms (warm), about 14.9x in this
mock run. These are not real LLM throughput or first-token latency measurements.

## Regression tests

Original: 6 passed, 94.38% line coverage. Revised: 14 passed, 97.21% line
coverage. Both run on the same installed dependencies; covered code changed.

## Reproduce

```bash
python benchmarks/http_bench.py --requests 200 --clients 1 8 --output benchmarks/local.csv
```

To compare with an unchanged checkout, supply `--source /path/to/original`.
The benchmark script launches and stops a dedicated server; avoid port 18765
if in use (set `--port`). Raw data:
[before](../benchmarks/results/before.csv), [after](../benchmarks/results/after.csv).
CI runs a shorter benchmark and uploads CSV artifacts.

## v2 local mock HTTP benchmark (28 December 2026)

Same loopback methodology, 100 requests per row, single process, in-memory
stores, 1 and 8 concurrent clients. Raw data: [v2-local.csv](../benchmarks/results/v2-local.csv).
Python 3.12.16; sandbox reported 9 logical CPUs. This is not a production or live-model benchmark.

| Scenario | Clients | RPS | p50 ms | p99 ms | HTTP 200 | HTTP 429 |
|---|---:|---:|---:|---:|---:|---:|
| Cold | 1 | 41.42 | 23.34 | 33.54 | 100 | 0 |
| Cold | 8 | 261.79 | 27.91 | 41.87 | 100 | 0 |
| Warm | 1 | 364.77 | 2.59 | 4.92 | 100 | 0 |
| Warm | 8 | 395.49 | 16.66 | 49.53 | 100 | 0 |
| Outage | 1 | 71.61 | 12.85 | 34.43 | 100 | 0 |
| Outage | 8 | 371.02 | 16.74 | 54.67 | 100 | 0 |
| Quota | 1 | 209.28 | 2.39 | 25.82 | 10 | 90 |
| Quota | 8 | 332.21 | 18.51 | 49.80 | 10 | 90 |

All 800 measured responses matched the expected outcomes. Warm cache was
100/100 hits in each run; forced outage served 100/100 fallback responses.
Warm single-client p50 was roughly 9 times lower than cold p50. These are
short non-identical runs; no v1-to-v2 speedup claimed. The updated CI
also benchmarks mock inference with real Redis and PostgreSQL, and uploads
both CSVs under gateway-http-benchmark. To reproduce shared-store results,
set GATEWAY_REDIS_URL and GATEWAY_DATABASE_URL to dedicated test services
before running the benchmark; each case creates an isolated namespace and
may leave test state. Never benchmark against production stores.

### Shared-storage CI run

[CI run 52324035090](https://github.com/Mohd-Mujeeb009/LLM-inference-gateway/actions/runs/52324035090)
tested Redis and PostgreSQL with the mock provider. All 24 tests passed
(95.24% statement coverage). 800 HTTP requests in each profile; no
unexpected HTTP status. Selected eight-client results:

| Scenario | In-memory RPS | Redis + PostgreSQL RPS | Shared p50 ms | Shared p99 ms |
|---|---:|---:|---:|---:|
| Cold | 340.29 | 298.64 | 23.83 | 42.98 |
| Warm | 1187.51 | 729.28 | 8.63 | 25.55 |
| Outage | 525.31 | 405.48 | 15.32 | 60.13 |
| Quota | 814.97 | 730.89 | 7.14 | 46.13 |

The shared path is slower in this run due in part to network and durable
database operations. It trades local-only speed for cross-process correctness
and persistence. Single-client shared warm p50 1.90 ms versus cold 23.39 ms
(12.3x lower latency for cache hits in this particular mock benchmark).
