# Measured HTTP load-test results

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
| Cold | 1 | 43.44 | 41.78 | 22.88 | 23.47 | 25.51 | 28.86 |
| Cold | 8 | 309.82 | 305.23 | 23.83 | 24.06 | 55.40 | 45.98 |
| Warm | 1 | 592.49 | 477.52 | 1.55 | 1.76 | 3.45 | 5.86 |
| Warm | 8 | 629.67 | 528.53 | 9.35 | 12.49 | 47.52 | 36.66 |
| Primary down | 1 | 76.84 | 69.52 | 12.35 | 13.44 | 43.92 | 33.76 |
| Primary down | 8 | 457.62 | 482.30 | 14.70 | 14.35 | 56.44 | 47.39 |
| Quota | 1 | 369.87 | 343.85 | 1.53 | 1.57 | 23.84 | 24.46 |
| Quota | 8 | 552.33 | 622.50 | 10.90 | 8.88 | 34.65 | 39.31 |

Both versions: 200/200 HTTP 200 for every cold, warm and outage case;
200/200 warm hits; 200/200 outage fallback responses; 10 HTTP 200 and
190 expected HTTP 429 for each quota case. No unexpected HTTP status.
Quota RPS counts rejected requests too, not inference throughput.

The improved cache is slower in this one run; the stricter key does more work,
and environmental variation is uncontrolled. No general performance gain is
claimed. The improvements primarily protect correctness, bounded memory and
failure isolation. After improvement, warm cache reduces single-client median
latency from 23.47 ms (cold) to 1.76 ms (warm), about 13.3x in this mock run.
These are not real LLM throughput or first-token latency measurements.

## Regression tests

Original: 6 passed, 94.38% line coverage. Revised: 13 passed, 96.88% line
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
