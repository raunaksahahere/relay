# Performance

Measured on 2026-12-25 with `make benchmark`: the Rust gateway against the Python engine it replaced.
Raw numbers: [`rust.json`](../benchmarks/results/rust.json),
[`python.json`](../benchmarks/results/python.json).

![Throughput and P95 latency of both engines by concurrency](../benchmarks/results/engines.svg)

## Setup

- One laptop: AMD Ryzen 5 5600H (12 threads), 7.1 GiB RAM, Linux. k6, the engine, PostgreSQL 18 with
  fsync on and Redis 7 share it, so they compete for the same CPU. A Relay demo stack without
  traffic was among 11 to 13 other containers.
- Each engine is limited to 4 CPUs and 1 GiB: one Rust process, or four Uvicorn workers. Accounting,
  limits and log level (warnings) are the same. Tracing is off. k6 calls the engine directly, not
  through the edge proxy.
- Simulated providers that answer after 50 ms. **No external provider was called.** Everything
  above 50 ms is Relay, the network between containers, timers and queueing.
- Requests of one short message with `max_tokens` 60. The rate limiter is active and set high. The
  cache is bypassed except in its own run.
- 10 seconds per level after a warm-up. Rust was measured twice and the tables show the second run:
  in the first, 200 clients reached only 1,618 requests/s with a P99 of 600 ms. Python was measured
  once.

## Results

| Clients | Requests/s, Rust | Python | P50, Rust | Python | P95, Rust | Python | P99, Rust | Python |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 17 | 16 | 57.2 ms | 62.2 ms | 58.2 ms | 64.2 ms | 58.9 ms | 65.3 ms |
| 10 | 171 | 144 | 58.2 ms | 69.0 ms | 60.3 ms | 75.5 ms | 62.3 ms | 78.9 ms |
| 25 | 422 | 283 | 58.6 ms | 87.4 ms | 63.6 ms | 106.8 ms | 66.2 ms | 117.5 ms |
| 50 | 842 | 399 | 58.3 ms | 117.8 ms | 65.1 ms | 169.6 ms | 74.0 ms | 244.8 ms |
| 100 | 1,547 | 335 | 62.8 ms | 278.3 ms | 75.7 ms | 426.4 ms | 86.9 ms | 518.5 ms |
| 200 | 1,899 | 371 | 102.2 ms | 502.3 ms | 127.5 ms | 782.5 ms | 137.6 ms | 914.1 ms |

At one client, Rust adds about 7 ms to the provider's 50 and Python about 12. Most of what is left is
PostgreSQL commits and round trips to the stores. Python runs out of its four CPUs near 50
clients. Rust uses 2.3 of them at 200.

| Case | Requests/s, Rust | Python | P95, Rust | Python |
| --- | ---: | ---: | ---: | ---: |
| Cache hits, 10 clients | 3,522 | 862 | 3.9 ms | 17.0 ms |
| Primary answers 503 at once, 1 client (all fell back) | 17 | 15 | 64.7 ms | 67.5 ms |
| One team budget, 1 client | 17 | 16 | 60.2 ms | 66.7 ms |
| One team budget, 50 clients | 493 | 254 | 154.2 ms | 364.7 ms |
| One team budget, 200 clients | 298 | 202 | 789.4 ms | 1,566.9 ms |
| Time to first token, 1 client | | | 33.8 ms | 37.1 ms |
| Time to first token, 50 clients | | | 40.1 ms | 91.5 ms |

The simulated provider sends its first token after 30 ms.

| Resources | Rust | Python |
| --- | ---: | ---: |
| CPU per request, 50 clients | 1.2 ms | 9.4 ms |
| Memory, 1 to 200 clients | 12 to 33 MiB | 400 to 411 MiB |

**One shared budget is still the bottleneck.** Its row is locked for every reservation, so the speed is
that of PostgreSQL's commits, not of the gateway. It is also the least repeatable number: with 200
clients, two runs on the same day gave 509 and 298 requests/s, and earlier runs 283 and 508.

**Streaming runs before and after are not comparable.** In the first run, the simulated provider
rounded each of its short pauses up to a full timer tick, which made streams up to 77 ms longer. Both
simulators were corrected and both engines measured again.

For a model that takes a second, either engine adds little. The gain is in CPU, memory, and latency
under load.

## Correctness under load

The runner fails if one of these does not hold. Both engines passed all of them in every run.

| Check | Rust | Python |
| --- | --- | --- |
| Limit of 600/min with a burst of 50, offered 200/s for 20 s; 250 possible | 249 admitted | 249 admitted, across four workers |
| Hard budget of $0.01, 100 parallel clients | $0.009990 in 270 requests, 15,520 refused | $0.009990 in 270 requests, 2,637 refused |
| Budget counter against the ledger | Equal | Equal |
| Reservations left open | 0 | 0 |
| Responses with any unexpected status, all runs | 0 | 0 |

Quotas and budgets shared by two gateway processes are covered by the test suite, not by this load.

## Before the Rust gateway

The first published numbers, of the Python engine without a CPU limit, are kept in
[`results.json`](../benchmarks/results/results.json) and its
[chart](../benchmarks/results/throughput-latency.svg).

| Clients | Requests/s | P50 | P95 | P99 | P50 above the provider |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 16 | 62.5 ms | 64.6 ms | 65.9 ms | 12.5 ms |
| 10 | 144 | 68.8 ms | 74.8 ms | 78.3 ms | 18.8 ms |
| 25 | 304 | 79.8 ms | 100.8 ms | 108.9 ms | 29.8 ms |
| 50 | 394 | 122.3 ms | 172.6 ms | 233.1 ms | 72.3 ms |
| 100 | 377 | 235.8 ms | 423.2 ms | 511.8 ms | 185.8 ms |
| 200 | 380 | 510.5 ms | 750.3 ms | 864.0 ms | 460.5 ms |

This machine saturates just under 400 requests per second. Beyond 50 clients, more load only adds
queueing. For a model that takes a second, 13 to 19 ms of overhead is under 2%.

| Case | Requests/s | P50 | P95 |
| --- | ---: | ---: | ---: |
| Cache hits, 10 clients | 835 | 11.0 ms | 16.6 ms |
| Primary answers 503 at once, 1 client (155 of 155 fell back) | 15 | 64.4 ms | 66.6 ms |
| One team budget, 1 client | 16 | 63.4 ms | 66.0 ms |
| One team budget, 50 clients | 256 | 172.6 ms | 362.4 ms |
| One team budget, 200 clients | 180 | 1,014.3 ms | 1,734.6 ms |

A fallback itself adds about 2 ms. A budget costs nothing noticeable
until many requests want its row at once; then that row lock is the bottleneck.

### What a profile changed

The first trial reached 252 requests/s at 50 clients. A py-spy profile had SQLAlchemy's
`Session.execute` in 24% of all samples, much of it building the same statements again for each
request, and a dependency that needlessly went through a thread pool. Building those statements once with
bound parameters gave 367 requests/s in the same short trial, 45% more, with the same SQL.

## Reproduce

```bash
make benchmark                                         # both engines, about 8 minutes; needs Docker and uv
python3 benchmarks/run.py --engine rust --seconds 2    # quick look, noisy
python3 benchmarks/run.py --engine python --workers 8  # another worker count
```

The runner starts its own Compose project (`relay-bench`) and removes it at the end. Stop other
load first: `machine.other_containers` in the results records what else was running.

## Not measured

Real provider latency, the edge proxy's share, several machines or gateway replicas, more than 200
clients, and long runs in which the request log grows large.
