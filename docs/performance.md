# Performance

Measured on 2026-12-28 with `make benchmark` (version 0.2.0): the Rust gateway against the Python
engine it replaced. Raw numbers: [`rust.json`](../benchmarks/results/rust.json),
[`python.json`](../benchmarks/results/python.json).

![Throughput and P95 latency of both engines by concurrency](../benchmarks/results/engines.svg)

## Setup

- One laptop: AMD Ryzen 5 5600H (12 threads), 7.1 GiB RAM, Linux, with a desktop session in use.
  k6, the engine, PostgreSQL 18 with fsync on and Redis 7 share it, so they compete for the same
  CPU. A Relay demo stack without traffic was running too.
- Each engine is limited to 4 CPUs and 1 GiB: one Rust process, or four Uvicorn workers. Accounting,
  limits and log level (warnings) are the same. Tracing is off. k6 calls the engine directly, not
  through the edge proxy.
- Simulated providers that answer after 50 ms. **No external provider was called.** Everything
  above 50 ms is Relay, the network between containers, timers and queueing.
- Requests of one short text message with `max_tokens` 60. Tools, structured output and embeddings
  are not load-tested. The rate limiter is active and set high. The cache is bypassed except in its
  own run.
- 10 seconds per level after a warm-up. The tables show the latest run.

## Results

| Clients | Requests/s, Rust | Python | P50, Rust | Python | P95, Rust | Python | P99, Rust | Python |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 18 | 16 | 56.8 ms | 61.8 ms | 57.7 ms | 63.2 ms | 58.9 ms | 63.9 ms |
| 10 | 169 | 143 | 58.9 ms | 69.7 ms | 61.3 ms | 75.5 ms | 63.1 ms | 79.3 ms |
| 25 | 413 | 269 | 59.8 ms | 91.9 ms | 65.0 ms | 105.8 ms | 69.2 ms | 127.7 ms |
| 50 | 803 | 368 | 60.7 ms | 128.1 ms | 72.1 ms | 185.5 ms | 78.8 ms | 253.7 ms |
| 100 | 1,307 | 305 | 74.0 ms | 305.9 ms | 95.0 ms | 481.5 ms | 108.1 ms | 591.4 ms |
| 200 | 1,396 | 336 | 138.9 ms | 540.0 ms | 170.4 ms | 891.0 ms | 187.5 ms | 1,048.2 ms |

At one client, Rust adds about 7 ms to the provider's 50 and Python about 12. Most of what is left is
PostgreSQL commits and round trips to the stores. Python runs out of its four CPUs near 50
clients.

| Case | Requests/s, Rust | Python | P95, Rust | Python |
| --- | ---: | ---: | ---: | ---: |
| Cache hits, 10 clients | 2,797 | 801 | 5.0 ms | 15.9 ms |
| Primary answers 503 at once, 1 client (all fell back) | 17 | 16 | 61.0 ms | 65.5 ms |
| One team budget, 1 client | 17 | 16 | 60.3 ms | 67.1 ms |
| One team budget, 50 clients | 453 | 233 | 167.5 ms | 421.6 ms |
| One team budget, 200 clients | 464 | 190 | 492.2 ms | 1,703.1 ms |
| Time to first token, 1 client | | | 33.3 ms | 35.8 ms |
| Time to first token, 50 clients | | | 34.7 ms | 77.8 ms |

The simulated provider sends its first token after 30 ms.

| Resources | Rust | Python |
| --- | ---: | ---: |
| CPU per request, 50 clients | 1.4 ms | 10.2 ms |
| Memory, 1 to 200 clients | 13 to 33 MiB | 408 to 420 MiB |

## How repeatable this is

Treat single numbers as good to about 25%. On 2026-12-28 the gateway of 0.2.0 and the one before
it were run alternately, twice each, on the same machine:

| Rust gateway | Requests/s at 200 clients | CPU per request, 10 to 200 clients |
| --- | --- | --- |
| Before 0.2.0 | 1,584 and 1,656 | 1.30 to 1.47 ms |
| 0.2.0 | 1,760 and 1,396 | 1.27 to 1.52 ms |

The ranges overlap, so no cost of the new features on plain text requests can be told apart from
noise. Cache hits are the least clear: 3,348 and 3,385 requests/s before, against 3,388, 2,563 and
2,797 in three runs of 0.2.0. Numbers
published for earlier versions were higher (about 1,900), and the old code no longer reaches them
on this machine today.

**One shared budget is still the bottleneck.** Its row is locked for every reservation, so the speed is
that of PostgreSQL's commits, not of the gateway. It is also the least repeatable number: between
282 and 509 requests/s for the same code.

For a model that takes a second, either engine adds little. The gain is in CPU, memory, and latency
under load.

## Correctness under load

The runner fails if one of these does not hold. Both engines passed all of them in every run.

| Check | Rust | Python |
| --- | --- | --- |
| Limit of 600/min with a burst of 50, offered 200/s for 20 s; 250 possible | 249 admitted | 249 admitted, across four workers |
| Hard budget of $0.01, 100 parallel clients | $0.009990 in 270 requests, 13,597 refused | $0.009990 in 270 requests, 2,397 refused |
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
