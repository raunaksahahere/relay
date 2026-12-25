# Performance

Measured on 2026-12-25 with `make benchmark`. Raw numbers:
[`benchmarks/results/results.json`](../benchmarks/results/results.json).

![Throughput and latency by concurrency](../benchmarks/results/throughput-latency.svg)

## Setup

- One laptop: AMD Ryzen 5 5600H (12 threads), 7.1 GiB RAM, Linux. k6, four Uvicorn workers,
  PostgreSQL 18 with fsync on and Redis 7 all share it, so they compete for the same CPU.
- Simulated providers that answer after 50 ms. **No external provider was called.** Everything
  above 50 ms is Relay, the network between containers and queueing.
- Non-streamed requests of one short message with `max_tokens` 60. The rate limiter is active and
  set high. The cache is bypassed except in its own run. Tracing is off.
- 10 seconds per level after a warm-up, one run per level. Repeated short runs varied by about 10%.

## Results

| Clients | Requests/s | P50 | P95 | P99 | P50 above the provider |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 15 | 64.5 ms | 66.5 ms | 67.6 ms | 14.5 ms |
| 10 | 146 | 68.2 ms | 74.8 ms | 78.9 ms | 18.2 ms |
| 25 | 289 | 82.1 ms | 109.8 ms | 119.8 ms | 32.1 ms |
| 50 | 407 | 116.6 ms | 162.6 ms | 236.3 ms | 66.6 ms |
| 100 | 333 | 281.7 ms | 416.2 ms | 495.5 ms | 231.7 ms |
| 200 | 361 | 509.3 ms | 803.7 ms | 950.2 ms | 459.3 ms |

This machine saturates near 400 requests per second. Beyond 50 clients, more load only adds
queueing. For a model that takes a second, 15 to 20 ms of overhead is about 2%.

| Case | Requests/s | P50 | P95 |
| --- | ---: | ---: | ---: |
| Cache hits, 10 clients | 864 | 11.4 ms | 16.4 ms |
| Primary answers 503 at once, 1 client (153 of 153 fell back) | 15 | 64.8 ms | 67.4 ms |
| One team budget, 1 client | 16 | 63.7 ms | 66.5 ms |
| One team budget, 50 clients | 255 | 172.2 ms | 372.5 ms |
| One team budget, 200 clients | 202 | 903.4 ms | 1,578.6 ms |

A fallback itself costs less than the variation between runs. A budget costs nothing noticeable
until many requests want its row at once; then that row lock is the bottleneck.

## Correctness under load

The runner fails if one of these does not hold.

| Check | Result |
| --- | --- |
| Limit of 600/min with a burst of 50, offered 200/s for 20 s across four workers | 249 admitted, 250 possible |
| Hard budget of $0.01, 100 parallel clients | $0.009990 spent in 270 requests, 2,753 refused |
| Budget counter against the ledger | Equal |
| Reservations left open | 0 |
| Responses with any unexpected status, all runs | 0 |

## What a profile changed

The first trial reached 252 requests/s at 50 clients. A py-spy profile had SQLAlchemy's
`Session.execute` in 24% of all samples, much of it building the same statements again for each
request, and a dependency that needlessly went through a thread pool. Building those statements once with
bound parameters gave 367 requests/s in the same short trial, 45% more, with the same SQL.

## Reproduce

```bash
make benchmark                             # about 3 minutes; needs Docker and uv
python3 benchmarks/run.py --seconds 2      # quick look, noisy
python3 benchmarks/run.py --workers 8      # another worker count
```

The runner starts its own Compose project (`relay-bench`) and removes it at the end. Stop other
load first: `machine.other_containers` in the results records what else was running.

## Not measured

Real provider latency, streaming under load, several machines, more than 200 clients, and long
runs in which the request log grows large.
