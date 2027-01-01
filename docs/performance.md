# Performance

For the latest version see [0.6.0 against 0.5.0](#060-against-050), and before that [0.5.0 against 0.4.0](#050-against-040), [0.4.0 against 0.3.0](#040-against-030) and
[0.3.0 against 0.2.0](#030-against-020). The rest of this page was measured on
2026-12-28 with `make benchmark` (version 0.2.0): the Rust gateway against the Python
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
- Requests of one short text message with `max_tokens` 60, except in
  [the workload runs](#tools-structured-output-embeddings-and-fallback). The rate limiter is active
  and set high. The cache is bypassed except in its own run.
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
| Memory, 1 to 200 clients, this load | 13 to 33 MiB | 408 to 420 MiB |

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

## Tools, structured output, embeddings and fallback

Measured on 2026-12-28 at commit `98a85da` with `benchmarks/workloads.py`, on the same laptop and
limits as above. Each workload ran 8 seconds per concurrency level, and the whole set was repeated
three times: Rust at 1, 10, 50 and 200 clients, Python at 1 and 50. The figures are medians. No
request failed on either engine. Raw runs:
[Rust](../benchmarks/results/workloads-rust.json),
[Python](../benchmarks/results/workloads-python.json), and the every-request fallback, run
separately, for [Rust](../benchmarks/results/workloads-rust-capability_fallback_every_request.json)
and [Python](../benchmarks/results/workloads-python-capability_fallback_every_request.json).

The providers are simulated inside the engine and answer after 50 ms (a refusal comes at once).
No request leaves the engine, so the cost of HTTP to a provider and of translating tools and
schemas into a vendor's format is **not** measured. "Relay" is latency minus provider time, from
the request records.

The large schema has 40 arrays of four-field objects. The two fallback cases send a tool call to a
policy whose first model cannot call tools and whose second fails. With the circuit open the
failing provider is skipped, which is what happens after five 503s. In the every-request case it
answers 429, which opens no circuit, so each request pays for a failed attempt.

### 50 clients

| Workload | Requests/s, Rust (min to max) | Python | P50 / P95 / P99 ms, Rust | Python | Relay P50 ms, Rust | Python | CPU ms/request, Rust | Python |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Text chat | 726 (716 to 833) | 231 (216 to 350) | 66 / 84 / 92 | 207 / 297 / 441 | 10.4 | 106.5 | 1.6 | 15.3 |
| One tool call | 691 (649 to 712) | 204 (204 to 346) | 70 / 91 / 104 | 227 / 354 / 506 | 12.8 | 119.3 | 1.6 | 16.9 |
| Three tool calls | 712 (699 to 731) | 206 (146 to 214) | 68 / 85 / 102 | 225 / 385 / 514 | 11.2 | 119.0 | 1.7 | 16.9 |
| Streamed tool call | 513 (508 to 522) | 180 (179 to 203) | 95 / 115 / 128 | 262 / 397 / 550 | 7.9 | 122.7 | 1.9 | 18.0 |
| JSON mode | 699 (656 to 836) | 225 (194 to 261) | 68 / 93 / 114 | 212 / 329 / 440 | 11.6 | 107.8 | 1.6 | 16.1 |
| Small JSON schema | 692 (524 to 701) | 226 (205 to 237) | 68 / 118 / 193 | 201 / 355 / 450 | 11.7 | 100.6 | 1.7 | 15.6 |
| Large JSON schema | 551 (513 to 682) | 188 (187 to 196) | 89 / 116 / 128 | 245 / 404 / 514 | 24.4 | 135.4 | 3.8 | 18.8 |
| One embedding | 735 (729 to 751) | 241 (240 to 256) | 65 / 84 / 93 | 197 / 293 / 395 | 9.5 | 97.6 | 1.4 | 15.0 |
| 64 embeddings | 706 (694 to 708) | 214 (203 to 226) | 69 / 88 / 104 | 216 / 325 / 460 | 11.6 | 110.5 | 1.9 | 16.4 |
| Fallback, circuit open | 717 (704 to 760) | 186 (146 to 250) | 68 / 86 / 98 | 246 / 436 / 510 | 11.1 | 131.1 | 1.7 | 18.5 |
| Fallback on every request | 579 (564 to 582) | 165 (152 to 200) | 83 / 115 / 133 | 269 / 470 / 672 | 22.0 | 154.1 | 2.2 | 20.9 |

### 1 client

| Workload | Requests/s, Rust (min to max) | Python | P50 / P95 / P99 ms, Rust | Python | Relay P50 ms, Rust | Python | CPU ms/request, Rust | Python |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Text chat | 17 (17 to 17) | 15 (15 to 15) | 58 / 61 / 62 | 65 / 75 / 78 | 4.0 | 10.0 | 2.7 | 10.9 |
| One tool call | 17 (17 to 17) | 15 (15 to 16) | 58 / 63 / 67 | 66 / 74 / 79 | 4.2 | 10.4 | 2.9 | 13.6 |
| Three tool calls | 17 (16 to 17) | 15 (15 to 15) | 59 / 65 / 73 | 66 / 74 / 80 | 4.5 | 10.6 | 3.2 | 13.6 |
| Streamed tool call | 11 (11 to 11) | 10 (10 to 10) | 89 / 93 / 96 | 98 / 104 / 108 | 4.0 | 11.5 | 4.1 | 17.0 |
| JSON mode | 17 (17 to 17) | 15 (15 to 15) | 58 / 64 / 68 | 65 / 75 / 78 | 4.2 | 10.1 | 2.9 | 13.6 |
| Small JSON schema | 17 (16 to 18) | 15 (15 to 15) | 58 / 62 / 65 | 65 / 73 / 77 | 4.2 | 10.1 | 2.9 | 13.1 |
| Large JSON schema | 17 (17 to 17) | 15 (15 to 15) | 59 / 64 / 68 | 66 / 73 / 78 | 4.8 | 10.3 | 4.1 | 14.3 |
| One embedding | 17 (17 to 17) | 15 (15 to 15) | 58 / 65 / 70 | 65 / 75 / 78 | 4.3 | 10.1 | 2.8 | 10.6 |
| 64 embeddings | 17 (16 to 17) | 15 (14 to 15) | 58 / 64 / 68 | 66 / 75 / 79 | 4.3 | 9.9 | 3.3 | 13.8 |
| Fallback, circuit open | 17 (17 to 17) | 15 (14 to 15) | 58 / 64 / 70 | 66 / 78 / 79 | 4.7 | 11.4 | 2.9 | 14.4 |
| Fallback on every request | 17 (16 to 17) | 15 (14 to 15) | 60 / 64 / 67 | 66 / 75 / 82 | 5.3 | 11.6 | 3.4 | 15.2 |

### Rust at 10 and 200 clients

| Workload | 10 clients: requests/s | P50 / P95 / P99 ms | 200 clients: requests/s (min to max) | P50 / P95 / P99 ms |
| --- | ---: | ---: | ---: | ---: |
| Text chat | 164 | 60 / 67 / 71 | 1,028 (829 to 1,184) | 187 / 276 / 315 |
| One tool call | 162 | 61 / 68 / 72 | 1,044 (1,032 to 1,125) | 186 / 243 / 259 |
| Three tool calls | 163 | 60 / 69 / 74 | 953 (911 to 991) | 194 / 286 / 368 |
| Streamed tool call | 107 | 92 / 103 / 104 | 919 (614 to 1,145) | 211 / 279 / 339 |
| JSON mode | 162 | 62 / 67 / 69 | 947 (708 to 1,908) | 199 / 291 / 317 |
| Small JSON schema | 157 | 63 / 73 / 78 | 1,138 (689 to 1,619) | 167 / 243 / 276 |
| Large JSON schema | 154 | 64 / 72 / 75 | 651 (586 to 1,062) | 304 / 365 / 398 |
| One embedding | 164 | 60 / 67 / 72 | 1,078 (997 to 1,142) | 177 / 262 / 276 |
| 64 embeddings | 160 | 62 / 70 / 73 | 813 (765 to 1,000) | 209 / 332 / 437 |
| Fallback, circuit open | 162 | 61 / 67 / 71 | 1,040 (923 to 1,219) | 183 / 254 / 306 |
| Fallback on every request | 156 | 63 / 71 / 75 | 688 (668 to 728) | 282 / 401 / 480 |

### Embedding throughput, batches of 64

| Clients | Vectors/s, Rust | Python |
| ---: | ---: | ---: |
| 1 | 1,075 | 966 |
| 10 | 10,234 | |
| 50 | 45,216 | 13,683 |
| 200 | 52,013 | |

### What the figures say

- Tool calls, JSON mode and a small schema cost about the same as text. The large schema roughly
  doubles the Rust gateway's CPU per request and its time in Relay at 50 clients.
- A failed attempt before the answer costs an extra reservation and release: about twice the time
  in Relay and a fifth of the throughput at 50 clients.
- A batch of 64 costs little more than one embedding, because the simulated provider takes the
  same time for both.
- Memory over the whole run stayed under 100 MiB for Rust and 430 MiB for Python. The Rust process
  does not return everything after the busiest levels: the every-request case alone stayed under
  40 MiB.

**Variation.** At 1 and 10 clients, repetitions mostly agree within a few percent. At 200 clients
Rust varied by up to 127% (JSON mode: 708 to 1,908 requests/s) while using only 1.3 to 2.4 of its 4
CPUs, so something else set the pace: most likely PostgreSQL and other work on this shared
laptop, which was in use during the run. Read the 200-client figures as a range, and do not rank
workloads by them. Python at 50 clients varied by up to 70%.

## 0.6.0 against 0.5.0

Measured on 2026-12-31 as below: `benchmarks/compare.py`, release builds, both versions side by side with the same limits (4 CPUs, 1 GiB), the load alternating
between them, five runs of 4 seconds each. Raw numbers: [`compare.json`](../benchmarks/results/v0.6.0/compare.json), [`new.json`](../benchmarks/results/v0.6.0/new.json).
No request failed. All providers are simulated and take 50 ms.

**A request that uses none of the new features is as fast as before.** Both versions run 12 database statements per request. Throughput stays within 3% where it was repeated. In these two tables CPU per request is up to 9% higher;
[a more careful comparison](#was-it-really-9-more-cpu) did not confirm that. They were measured before streams were made cheaper. Peak memory of the gateway stayed under 68 MiB.

| Request, clients | Requests/s, 0.5.0 | 0.6.0 | P50 ms | | P95 ms | | P99 ms | | CPU ms/request | |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| text x1 | 17 (16 to 18) | 17 (16 to 18) | 57 | 57 | 59 | 58 | 62 | 59 | 2.38 | 2.41 |
| text x10 | 170 (163 to 171) | 170 (159 to 171) | 58 | 58 | 61 | 61 | 64 | 63 | 1.36 | 1.39 |
| text x25 | 420 (382 to 423) | 412 (376 to 422) | 59 | 60 | 64 | 65 | 69 | 68 | 1.31 | 1.29 |
| text x50 | 820 (643 to 847) | 822 (662 to 840) | 59 | 59 | 69 | 68 | 74 | 77 | 1.31 | 1.33 |
| text x100 | 1,442 (1,361 to 1,553) | 1,407 (820 to 1,577) | 67 | 69 | 82 | 86 | 91 | 93 | 1.34 | 1.39 |
| text x200 | 1,410 (381 to 1,838) | 1,678 (516 to 1,894) | 114 | 116 | 242 | 143 | 444 | 157 | 1.35 | 1.33 |
| stream x50 | 534 (472 to 542) | 394 (367 to 535) | 92 | 114 | 105 | 179 | 110 | 193 | 2.48 | 2.49 |
| tools x50 | 801 (492 to 838) | 806 (440 to 834) | 60 | 60 | 72 | 72 | 78 | 78 | 1.39 | 1.39 |
| json schema x50 | 829 (656 to 845) | 805 (649 to 848) | 59 | 60 | 69 | 70 | 74 | 77 | 1.34 | 1.46 |
| embeddings, 64 inputs x10 | 168 (147 to 168) | 167 (135 to 169) | 59 | 59 | 63 | 63 | 74 | 73 | 1.71 | 1.73 |
| failover on every request x50 | 701 (386 to 719) | 692 (529 to 715) | 71 | 72 | 83 | 82 | 88 | 92 | 1.70 | 1.69 |
| OpenAI over HTTP x50 | 823 (471 to 847) | 817 (578 to 850) | 59 | 59 | 72 | 70 | 80 | 80 | 1.46 | 1.46 |
| OpenAI over HTTP, stream x50 | 810 (610 to 824) | 800 (405 to 822) | 59 | 60 | 72 | 74 | 82 | 82 | 1.64 | 1.67 |
| Anthropic over HTTP x50 | 834 (436 to 848) | 831 (513 to 852) | 58 | 58 | 68 | 68 | 76 | 77 | 1.41 | 1.46 |
| Ollama over HTTP x50 | 837 (828 to 843) | 839 (793 to 848) | 58 | 58 | 67 | 66 | 75 | 74 | 1.40 | 1.44 |
| OpenAI-compatible x50 | 829 (690 to 844) | 832 (457 to 845) | 58 | 58 | 69 | 71 | 113 | 78 | 1.41 | 1.46 |
| Gemini, stream x50 | 794 (441 to 828) | 661 (456 to 808) | 62 | 64 | 72 | 137 | 81 | 165 | 1.64 | 1.69 |
| policy of 50 models x50 | 757 (466 to 790) | 790 (486 to 798) | 63 | 62 | 78 | 69 | 89 | 85 | 2.51 | 2.33 |

The machine was in use, and many runs of both versions fell to half their speed. So the four rows with the largest differences were run again, twelve times each
([`recheck.json`](../benchmarks/results/v0.6.0/recheck.json)). The drop in both streams did not come back:

| Request, clients | Requests/s, 0.5.0 | 0.6.0 | P50 ms | | P95 ms | | P99 ms | | CPU ms/request | |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| text x200 | 1,280 (610 to 1,904) | 1,299 (568 to 1,851) | 121 | 140 | 257 | 261 | 299 | 287 | 1.29 | 1.37 |
| stream x50 | 531 (335 to 545) | 523 (332 to 537) | 91 | 92 | 104 | 107 | 111 | 117 | 2.38 | 2.59 |
| Gemini, stream x50 | 790 (424 to 835) | 789 (600 to 824) | 61 | 61 | 76 | 76 | 86 | 86 | 1.74 | 1.77 |
| json schema x50 | 822 (466 to 835) | 802 (493 to 832) | 59 | 60 | 70 | 73 | 79 | 79 | 1.35 | 1.40 |

### Was it really 9% more CPU?

That could not be confirmed. The rows above come from a machine in use, and nothing said how much two runs of the *same* version differ. `benchmarks/ab.py` measures that: 0.5.0 runs twice under two names, all versions get the same fixed
rate of requests, in changing order, ten times 4 seconds ([`cpu.json`](../benchmarks/results/v0.6.0/cpu.json)). CPU in ms per request, medians; in brackets the 95% interval of the difference in percent.

| Request | 0.5.0 | 0.6.0 before | 0.6.0 now | 0.5.0 against itself | 0.6.0 before | 0.6.0 now |
| --- | ---: | ---: | ---: | --- | --- | --- |
| text | 1.33 | 1.34 | 1.35 | +2.1% (+0 to +23) | -1.7% (-19 to +2) | -4.1% (-13 to +3) |
| stream | 2.89 | 2.85 | 2.57 | +0.2% (-11 to +2) | +2.0% (-2 to +22) | -7.1% (-12 to -5) |
| stream over HTTP | 1.71 | 1.75 | 1.73 | +1.6% (-3 to +31) | -1.4% (-17 to +4) | -1.6% (-6 to +7) |

- **0.6.0 before the change** did not differ measurably from 0.5.0. The intervals are wide, so a few percent more cannot be ruled out. Per request it adds a few columns and facts for simulations, per chunk nothing.
- **Looking for the cause showed something older**: the gateway wrote the whole JSON around every streamed word again. Now it does so once per stream, and a chunk takes 0.05 µs instead of 1.8. The output is the same to the byte.
  A simulated stream, which has a few dozen short chunks, measured 11% less CPU than just before (8 to 23%). The chunks alone explain about 3%, so expect something nearer to that. With the few chunks of the HTTP fixture there is no
  measurable difference.
- Accounting, guardrails and what is recorded are unchanged.

### What the new features cost

`benchmarks/insights.py`, 2027-01-01 on the final gateway, five runs of 4 seconds, 50 clients ([`insights.json`](../benchmarks/results/v0.6.0/insights.json)). **The embedding model is simulated and also takes 50 ms**, as
long as the simulated answer. A real local one took 21 ms ([measured](guides/semantic-cache.md#with-a-real-model)), a real answer takes seconds. [When the semantic cache pays](guides/semantic-cache.md#when-it-pays) has other delays.

| Case, 50 clients | Requests/s | P50 ms | P95 ms | P99 ms | CPU ms/request |
| --- | ---: | ---: | ---: | ---: | ---: |
| No cache (both off) | 815 (403 to 826) | 60 | 69 | 79 | 1.30 |
| Exact cache, hit | 4,648 (1,690 to 4,758) | 10 | 13 | 17 | 0.58 |
| Semantic cache, hit | 748 (408 to 804) | 63 | 81 | 145 | 1.69 |
| Semantic cache, miss against 128 answers | 423 (310 to 425) | 115 | 135 | 143 | 2.19 |
| Semantic cache, observing a match | 424 (413 to 427) | 115 | 129 | 138 | 2.17 |
| Embedding one question, nothing else | 800 (763 to 818) | 61 | 72 | 81 | 1.26 |
| No cache, no simulation running | 816 (526 to 821) | 60 | 70 | 80 | 1.36 |
| No cache, while simulations of 5,000 requests run | 794 (372 to 807) | 60 | 73 | 80 | 1.46 |

- **Exact cache**: the only one that makes a request much faster.
- **Semantic cache**: a hit replaces the answer's time by the embedding's. A miss, and every request in observe mode, takes both and five more database statements.
- **Simulation**: 5,000 requests take 5.8 to 6.6 seconds of work, after waiting for the worker's next look.

### Larger histories

`benchmarks/history.py`: requests copied over 29 days, PostgreSQL limited to 512 MiB ([`history.json`](../benchmarks/results/v0.6.0/history.json)).

| Requests of the team in 30 days | Simulation of 5,000 | Costs by model | Costs by session | Forecast | Semantic cache page |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 50,000 | 4.9 to 5.1 s | 0.19 s | 0.24 s | 0.03 s | 0.03 s |
| 200,000 | 5.5 to 6.2 s | 3.58 s | 5.72 s | 0.12 s | 0.19 s |
| 500,000 | 5.3 to 5.7 s | 23.63 s | 24.18 s | 0.35 s | 1.26 s |

- **Simulations do not get slower**: the sample is at most 5,000.
- **The cost report does**, out of proportion once the request log no longer fits into the database's memory, because it reads every request of the period. At 200,000 requests in 30 days choose a shorter period or give PostgreSQL more
  memory. An index would speed it up and make every live request write more, so there is none.
- A report is stopped after 60 seconds with `report_timeout` and a hint to choose a shorter period. The page says when it takes long, when it was calculated, and does not ask again until it is reloaded. Leaving the page does not stop the query in the database before that.
- **Planned for v0.7.0**: make the cost report scale, for example with daily sums, measured against what they add to each request.

## 0.5.0 against 0.4.0

Measured on 2026-12-29 with `benchmarks/compare.py`, release builds, both versions side by side with the same limits (4 CPUs, 1 GiB) and the load
alternating between them. Five runs of 4 seconds each. Raw numbers: [`compare.json`](../benchmarks/results/v0.5.0/compare.json),
[`new.json`](../benchmarks/results/v0.5.0/new.json). Medians; requests per second also show the lowest and highest run. No request failed. All providers are
simulated and take 50 ms.

**0.5.0 costs a little more.** CPU per request is up to 9% higher, about 0.1 ms. Up to 50 clients, throughput and median latency stay within 3%. At 200
clients 0.5.0 served 8% fewer requests per second in this run; the runs spread widely there. Both versions run 12 database statements per request.

| Request, clients | Requests/s, 0.4.0 | 0.5.0 | P50 ms | | P95 ms | | P99 ms | | CPU ms/request | |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| text x1 | 17 (17 to 18) | 18 (17 to 18) | 57 | 57 | 58 | 58 | 61 | 61 | 2.33 | 2.33 |
| text x10 | 171 (170 to 172) | 170 (168 to 172) | 58 | 58 | 60 | 60 | 71 | 62 | 1.31 | 1.38 |
| text x25 | 413 (395 to 427) | 415 (409 to 422) | 60 | 60 | 64 | 65 | 66 | 68 | 1.22 | 1.30 |
| text x50 | 831 (815 to 838) | 821 (816 to 826) | 58 | 59 | 69 | 70 | 75 | 77 | 1.21 | 1.29 |
| text x100 | 1,552 (1,524 to 1,573) | 1,519 (1,266 to 1,567) | 62 | 63 | 78 | 77 | 92 | 90 | 1.20 | 1.27 |
| text x200 | 1,953 (1,838 to 2,038) | 1,798 (1,084 to 1,967) | 100 | 107 | 121 | 126 | 130 | 133 | 1.22 | 1.32 |
| stream x50 | 533 (506 to 537) | 536 (504 to 539) | 90 | 90 | 106 | 106 | 111 | 114 | 2.29 | 2.40 |
| tools x50 | 826 (821 to 842) | 824 (807 to 831) | 59 | 59 | 69 | 70 | 74 | 79 | 1.23 | 1.31 |
| json schema x50 | 825 (671 to 830) | 820 (810 to 828) | 59 | 59 | 71 | 71 | 75 | 76 | 1.24 | 1.32 |
| embeddings, 64 inputs x10 | 169 (167 to 170) | 169 (164 to 169) | 59 | 59 | 61 | 62 | 64 | 64 | 1.59 | 1.69 |
| failover on every request x50 | 702 (632 to 716) | 684 (610 to 704) | 71 | 72 | 82 | 83 | 92 | 91 | 1.58 | 1.67 |
| OpenAI over HTTP x50 | 836 (835 to 837) | 832 (812 to 846) | 58 | 58 | 68 | 68 | 76 | 76 | 1.36 | 1.44 |
| OpenAI over HTTP, stream x50 | 820 (639 to 835) | 812 (721 to 821) | 59 | 59 | 71 | 70 | 77 | 89 | 1.56 | 1.63 |
| Anthropic over HTTP x50 | 843 (816 to 848) | 834 (697 to 840) | 58 | 58 | 65 | 68 | 75 | 74 | 1.36 | 1.43 |
| Ollama over HTTP x50 | 834 (794 to 848) | 839 (548 to 850) | 58 | 58 | 68 | 67 | 75 | 74 | 1.33 | 1.41 |
| OpenAI-compatible x50 | 838 (815 to 852) | 833 (694 to 843) | 58 | 58 | 67 | 66 | 75 | 80 | 1.35 | 1.44 |
| Gemini, stream x50 | 804 (784 to 831) | 799 (785 to 819) | 60 | 60 | 71 | 73 | 77 | 79 | 1.57 | 1.63 |
| policy of 50 models x50 | 773 (759 to 810) | 754 (737 to 795) | 63 | 64 | 71 | 77 | 87 | 88 | 2.43 | 2.62 |

The gateway's memory stayed under 70 MiB with both versions.

### Where the difference comes from

Looked for with three further runs, each on the same machine with the same stacks:

| Run | Found |
| --- | --- |
| One build per milestone of 0.5.0, 50 clients, seven runs of 6 s | CPU per request 1.24 ms at 0.4.0 and 1.29 at the end. The one step was the milestone that added sessions, projects and end users (+3%), which is near what two builds of the same code can differ by |
| 0.4.0 and 0.5.0 at 1 to 200 clients, seven runs of 7 s | No difference up to 50 clients; 4% fewer requests at 100 and 10% at 200 |
| 200 clients, 0.5.0 with and without its four new indexes on the request table, six runs | 1,761 requests per second with them, 1,834 without, 1,927 on 0.4.0. Database time per request 1.56, 1.42 and 1.47 ms |

So the cost is spread out. No single statement, write or lock is behind it. About half of the loss under heavy load is the upkeep of the four indexes
(session, project, end user and prompt); the rest is CPU in the gateway, which reads more headers and writes wider records. The ranges of these runs
overlap, so take the halves as rough. The indexes stay: without them the pages for sessions, projects and prompts would read every request of a team.
No CPU profile was taken, because the machine does not allow `perf` without raised privileges.

Two small savings came out of it: the key lookup reads the parent key only when there is one, and request headers are copied only for requests with
images. Alone they changed little, within the variation between runs.

### What the new controls cost

Each row is a team that uses one of them; the first row uses none.

| Request, clients | Requests/s | P50 ms | P95 ms | P99 ms | CPU ms/request | Statements |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| nothing on x50 | 816 (535 to 836) | 59 | 72 | 80 | 1.26 | 12 |
| session, project and end user x50 | 823 (805 to 839) | 59 | 71 | 77 | 1.32 | 12 |
| budget of a project and per end user x50 | 370 (358 to 373) | 124 | 204 | 248 | 1.74 | 22 |
| a budget of the team x50 | 478 (475 to 485) | 96 | 153 | 191 | 1.56 | 17 |
| prompt by name x50 | 824 (811 to 830) | 59 | 69 | 79 | 1.32 | 12 |
| conditions on every rule x50 | 821 (652 to 833) | 59 | 69 | 77 | 1.32 | 12 |
| the same policy without conditions x50 | 824 (690 to 836) | 59 | 72 | 78 | 1.31 | 12 |
| guardrails, preview x50 | 800 (759 to 820) | 59 | 71 | 81 | 1.32 | 12 |
| guardrails, enforced x50 | 804 (789 to 826) | 60 | 70 | 80 | 1.33 | 12 |
| nothing on, stream x50 | 535 (500 to 546) | 90 | 105 | 109 | 2.41 | 12 |
| guardrails, enforced, stream held x50 | 535 (505 to 540) | 91 | 104 | 108 | 1.63 | 12 |
| Messages, native x50 | 827 (505 to 850) | 58 | 71 | 76 | 1.44 | 12 |
| Messages, native stream x50 | 809 (726 to 836) | 60 | 73 | 78 | 1.60 | 12 |
| Messages, translated x50 | 837 (817 to 853) | 58 | 66 | 76 | 1.48 | 12 |

- **Budgets are what costs time**, as before: each is a row that all its requests lock. These runs are the worst case, with every request in one project and from
  one end user. The two budgets together allow about 370 requests per second, one of the team 478. With a budget per end user alone, different end users do not wait for each other.
- Labels, conditions, a prompt by name and guardrails (seven patterns and 50 words, on short texts) are within the variation between runs. Longer texts take longer to check.
- A held stream takes no longer in all, but its first text comes at the end instead of after 30 ms.
- A first run showed the memory grow by 50 MiB for two teams with guardrails, because each team compiled the patterns for itself. They are shared now, and it does not grow.

Time to the first text of a stream, one request at a time, 60 requests, median and P95: chat 34.7 and 36.9 ms with 0.4.0, 34.9 and 36.0 ms with 0.5.0.
The simulated provider sends it after 30 ms.

## 0.4.0 against 0.3.0

Measured on 2026-12-28 with `benchmarks/compare.py`, release builds, both versions running side by side with the same limits
(4 CPUs, 1 GiB) and the load alternating between them. Five runs of 5 seconds each. Raw numbers:
[`compare.json`](../benchmarks/results/v0.4.0/compare.json), [`new.json`](../benchmarks/results/v0.4.0/new.json).
Medians; requests per second also show the lowest and highest run. No request failed. All providers are simulated and take 50 ms.

| Request, clients | Requests/s, 0.3.0 | 0.4.0 | P50 ms | | P95 ms | | P99 ms | | CPU ms/request | |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| text x1 | 18 (17 to 18) | 18 (18 to 18) | 57 | 57 | 58 | 58 | 60 | 59 | 2.15 | 2.20 |
| text x50 | 840 (803 to 850) | 841 (831 to 845) | 58 | 58 | 69 | 66 | 75 | 75 | 1.19 | 1.19 |
| text x200 | 1,976 (1,890 to 2,023) | 2,005 (1,809 to 2,013) | 98 | 97 | 123 | 120 | 134 | 129 | 1.20 | 1.18 |
| stream x50 | 540 (536 to 544) | 541 (534 to 543) | 90 | 90 | 101 | 101 | 107 | 106 | 2.25 | 2.23 |
| tools x50 | 832 (816 to 841) | 824 (812 to 832) | 58 | 59 | 69 | 69 | 76 | 74 | 1.22 | 1.24 |
| json schema x50 | 833 (815 to 842) | 828 (805 to 846) | 58 | 58 | 69 | 67 | 76 | 74 | 1.22 | 1.23 |
| embeddings, 64 inputs x10 | 169 (169 to 170) | 170 (167 to 170) | 59 | 59 | 61 | 61 | 64 | 64 | 1.61 | 1.60 |
| failover on every request x50 | 721 (702 to 729) | 712 (698 to 740) | 69 | 70 | 79 | 79 | 86 | 85 | 1.51 | 1.52 |
| OpenAI over HTTP x50 | 856 (844 to 861) | 852 (672 to 859) | 57 | 57 | 64 | 65 | 73 | 76 | 1.31 | 1.32 |
| OpenAI over HTTP, stream x50 | 830 (826 to 834) | 834 (828 to 847) | 58 | 58 | 69 | 67 | 77 | 74 | 1.50 | 1.53 |
| Anthropic over HTTP x50 | 851 (810 to 856) | 850 (841 to 854) | 57 | 58 | 65 | 65 | 73 | 75 | 1.32 | 1.33 |
| Ollama over HTTP x50 | 852 (835 to 855) | 851 (818 to 860) | 57 | 57 | 64 | 64 | 72 | 77 | 1.30 | 1.30 |
| OpenAI-compatible x50 | 851 (817 to 857) | 854 (836 to 855) | 57 | 57 | 67 | 65 | 75 | 72 | 1.31 | 1.31 |
| Gemini, stream x50 | 820 (808 to 831) | 823 (809 to 842) | 59 | 59 | 69 | 69 | 76 | 75 | 1.50 | 1.51 |
| policy of 50 models x50 | 792 (750 to 801) | 799 (793 to 805) | 61 | 61 | 72 | 68 | 88 | 79 | 2.21 | 2.20 |

- **No change in throughput, latency or CPU** beyond the variation between runs.
- Both versions send the same number of database statements, 12 per request.
- **Memory is higher.** Peaks were 49 to 53 MiB for 0.3.0 and 76 to 83 MiB for 0.4.0. That is not a fair pair, because
  0.4.0 also served the images below between these runs. In a single short pass before any image it was 59 against 46 MiB, so part of
  the difference is real.

### New in 0.4.0

"Translated" goes to a provider without a Responses API. An image is a PNG of 512 by 384 pixels and 200 KB.

| Request, clients | Requests/s | P50 ms | P95 ms | P99 ms | Relay's own time, P50 ms | CPU ms/request |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Responses x50 | 841 (836 to 850) | 58 | 66 | 76 | 4.8 | 1.41 |
| Responses, stream x50 | 802 (772 to 813) | 60 | 73 | 77 | 6.4 | 1.62 |
| Responses, translated x50 | 833 (720 to 846) | 58 | 69 | 78 | 5.0 | 1.43 |
| Responses, translated stream x50 | 791 (773 to 820) | 60 | 72 | 77 | 6.1 | 1.60 |
| Responses, tools x50 | 850 (835 to 854) | 57 | 66 | 75 | 4.6 | 1.44 |
| Responses, JSON schema x50 | 842 (737 to 852) | 58 | 67 | 74 | 4.7 | 1.48 |
| Responses, 1 image x10 | 166 (155 to 168) | 59 | 63 | 69 | 4.8 | 3.30 |
| Responses, 4 images x10 | 139 (131 to 140) | 68 | 85 | 105 | 6.7 | 8.37 |
| chat, 1 image x10 | 166 (165 to 168) | 59 | 63 | 68 | 4.8 | 3.19 |
| chat, 1 image to Anthropic x10 | 166 (165 to 168) | 59 | 64 | 68 | 4.8 | 3.26 |

- The Responses API has the latency and throughput of Chat Completions over HTTP and needs about 0.1 ms more CPU per request, translated or not.
- An image of 200 KB adds about 2 ms of CPU to a request: receiving, checking, encoding and sending it. Four images take
  8.4 ms, and throughput at 10 clients falls from 166 to 139 requests per second.
- The gateway peaked at 113 MiB with ten clients sending four images each. For larger images see [below](#images-memory-and-limits).
- Time to the first event and to the first text, one stream at a time on the simulated providers, over 60 streams (P50 / P95):
  chat 34.8 / 36.2 ms in 0.3.0 and 34.8 / 35.8 ms in 0.4.0; Responses 34.8 / 36.1 ms and 34.9 / 36.2 ms; translated 34.6 / 35.8 ms for both.
- The JSON schema row was measured on its own, right after the rest. In the first run the fixture server answered with text that
  was not JSON, which Relay refuses. The fixture was corrected, and the script now stops when a request fails.

### Images: memory and limits

Measured on 2026-12-28 with [`benchmarks/images.py`](../benchmarks/images.py) on the final build, one gateway with its default limits in a container of 512 MB. Three
seconds per row, 10 clients unless noted, simulated providers. Raw numbers: [`images.json`](../benchmarks/results/v0.4.0/images.json). Memory is the resident size of the gateway
process, sampled 50 times a second. CPU includes refused requests.

| Request | Public: answered, 503 | P50 / P95 ms | CPU ms/request | Peak, 3 s later MiB | Playground: answered, 503 | Peak MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| text | 141, 0 | 211 / 257 | 1.9 | 23, 23 | 140, 0 | 24 |
| PNG, 200 KB | 140, 0 | 216 / 243 | 3.2 | 34, 32 | 140, 0 | 42 |
| PNG, 3.7 MB | 119, 0 | 259 / 376 | 44 | 118, 42 | 70, 91 | 94 |
| JPEG, 3.9 MB, 5.2 megapixels | 123, 0 | 240 / 349 | 35 | 122, 46 | 86, 178 | 108 |
| PNG, 25 megapixels of one colour, 84 KB | 140, 0 | 221 / 232 | 12 | 49, 48 | 133, 0 | 48 |
| three PNGs, 11 MB | 25, 100 | 582 / 634 | 42 | 140, 48 | 31, 78 | 138 |
| three PNGs, 11 MB, 30 clients | 23, 186 | 650 / 981 | 41 | 155, 55 | 22, 103 | 136 |
| damaged PNG, 3.7 MB, refused with 400 | 326 refused | | 55 | 131, 58 | 191 refused, 18 | 107 |

- **Memory is bounded and comes back.** The container peaked at 165 MiB of its 512 and never reached its limit. Three rounds of ten clients that left after half
  a second behaved the same, and the next request was answered.
- 503 `overloaded` is the limit at work: a gateway holds 64 MB of large bodies, which is four of 15 MB. The dashboard API passes on four large bodies at a time.
- Every limit (size, total size, number, side, pixels, total pixels, body) gives the same error on both endpoints.
- **This found two faults, both fixed.** The C library kept the memory of large bodies: repeated load took the gateway to its container's limit of 512 MiB and into swap, and it stayed there.
  And a body of more than 8 MB that was refused for lack of room got a cut connection instead of the reason.
  The memory setting costs CPU on large bodies: 44 instead of 38 ms for a PNG of 3.7 MB, and nothing measurable for text.
- 0.3.0 has no images and takes 1 MB at most, so only the text row compares with it. The two tables above were measured before these fixes.

### Replacing containers

About 20 requests per second to each address through the edge while containers are replaced, on one machine, 2026-12-28. Measured once or twice each, so read them as an order of magnitude.

| Case | 503 answers on the affected address | Streams that were open |
| --- | --- | --- |
| One gateway, edge as in 0.3.0, addresses change | API: for 36 s, of which 23 s after it was healthy again | not measured |
| The same, fixed | API: for 9 s, none after it was healthy | not measured |
| One gateway replaced while streaming | for 4 s: the old one finishes its streams, then the new one starts | 3 of 3 complete |
| Two gateways, one after the other | for 1.1 and 2.5 s, 11 and 17 requests | 3 of 3 complete |

The cause: while a container is away, Docker's DNS answers "server failure", and nginx waited its `resolver_timeout`, 30 seconds by default, before asking again. The edge now sets 2 seconds and
looks names up every second instead of every five. `scripts/check_replacement.py` repeats the case in CI; with the old configuration it fails.
What remains with two gateways needs a proxy that is told *before* a replica stops. Repeating failed requests would hide it too, but could run and bill a request twice.

## 0.3.0 against 0.2.0

Measured on 2026-12-28 with `benchmarks/compare.py`: both versions run at the same time as separate stacks
with the same limits, and the load alternates between them, changing who goes first. Five runs of
6 seconds each. Raw numbers: [`compare.json`](../benchmarks/results/v0.3.0/compare.json),
[`new-in-0.3.json`](../benchmarks/results/v0.3.0/new-in-0.3.json).

Medians; requests per second also show the lowest and highest run. "Over HTTP" calls a local
fixture server that answers after 50 ms in the vendor's format. The rest uses the simulated providers
inside the gateway. No request failed.

| Request, clients | Requests/s, 0.2.0 | 0.3.0 | P50 ms | | P95 ms | | P99 ms | | CPU ms/request | |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| text x1 | 18 (17 to 18) | 18 (17 to 18) | 57 | 57 | 59 | 58 | 60 | 60 | 2.38 | 2.27 |
| text x50 | 839 (767 to 843) | 822 (783 to 836) | 58 | 59 | 68 | 70 | 73 | 76 | 1.16 | 1.22 |
| text x200 | 1,326 (1,259 to 1,994) | 1,770 (1,250 to 1,997) | 107 | 107 | 198 | 133 | 208 | 148 | 1.20 | 1.22 |
| stream x50 | 539 (518 to 545) | 540 (513 to 545) | 90 | 90 | 104 | 103 | 112 | 107 | 2.23 | 2.30 |
| tools x50 | 836 (824 to 836) | 835 (793 to 846) | 58 | 59 | 68 | 68 | 74 | 73 | 1.20 | 1.26 |
| json schema x50 | 838 (821 to 846) | 837 (826 to 840) | 58 | 58 | 67 | 68 | 73 | 74 | 1.21 | 1.27 |
| embeddings, 64 inputs x10 | 169 (162 to 170) | 169 (164 to 170) | 59 | 59 | 61 | 61 | 63 | 63 | 1.54 | 1.58 |
| failover on every request x50 | 705 (635 to 733) | 714 (680 to 730) | 71 | 70 | 79 | 79 | 83 | 84 | 1.50 | 1.55 |
| OpenAI over HTTP x50 | 851 (838 to 864) | 856 (600 to 857) | 58 | 57 | 65 | 65 | 73 | 73 | 1.32 | 1.33 |
| OpenAI over HTTP, stream x50 | 827 (793 to 841) | 832 (813 to 844) | 58 | 59 | 71 | 69 | 76 | 75 | 1.49 | 1.55 |
| Anthropic over HTTP x50 | 847 (842 to 858) | 852 (838 to 856) | 57 | 57 | 66 | 65 | 73 | 72 | 1.30 | 1.34 |
| Ollama over HTTP x50 | 846 (792 to 857) | 854 (798 to 863) | 58 | 57 | 65 | 65 | 73 | 78 | 1.30 | 1.32 |

- **No regression in throughput or latency.** All differences are smaller than the spread between
  runs. That includes 200 clients, where 0.3.0 looks a third faster: the runs of both versions range
  from 1,250 to 2,000, so this is noise and not an improvement.
- **CPU per request rose by 1 to 5% in most workloads**, 0.02 to 0.07 ms. It is small but consistent.
- Both versions send the same number of database statements, 12 per request.
- Memory of the gateway was 27 MiB for 0.2.0 and 47 MiB for 0.3.0, but this is not a fair pair: the new
  version also served the requests below, with 15 more deployments loaded. Before those began, it
  was 19 to 33 MiB against 12 to 32 MiB.

### New in 0.3.0

| Request | Requests/s | P50 ms | P95 ms | P99 ms | CPU ms/request | Relay's own time, P50 ms | Database ms/request |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| OpenAI-compatible x50 | 846 (599 to 857) | 58 | 67 | 75 | 1.34 | 4.8 | 1.1 |
| OpenAI-compatible, stream x50 | 828 (783 to 838) | 58 | 70 | 77 | 1.56 | 5.1 | 1.2 |
| OpenAI-compatible, tools x50 | 842 (787 to 855) | 58 | 67 | 74 | 1.41 | 4.9 | 1.0 |
| Gemini x50 | 847 (581 to 859) | 58 | 67 | 74 | 1.37 | 4.7 | 1.0 |
| Gemini, stream x50 | 764 (554 to 813) | 64 | 74 | 347 | 1.57 | 8.5 | 1.4 |
| policy of 1 model x50 | 847 (663 to 862) | 58 | 66 | 74 | 1.36 | 4.7 | 1.3 |
| policy of 10 models x50 | 820 (604 to 841) | 59 | 72 | 81 | 1.68 | 5.3 | 1.5 |
| policy of 50 models x50 | 702 (690 to 734) | 69 | 83 | 96 | 3.12 | 11.7 | 2.0 |

- The OpenAI-compatible preset costs the same as the OpenAI one: it is the same adapter.
- Choosing among 10 models adds about 0.3 ms of CPU, among 50 about 1.8 ms and 7 ms at the median. This was
  measured before the improvement [below](#policies-with-many-models).
- Some of these runs have a slow outlier (see the lowest figures). It hit different
  workloads, with database time rising tenfold at the same moment, which suggests the shared disk.

### Policies with many models

The first measurement of a policy of 50 models showed 7 ms more at the median than one model. A second one,
[`routing.py`](../benchmarks/routing.py), looks for the cause. It takes the stages from each request's own timeline.
"Before" is commit 70c3d3c, "after" is this release; 50 clients, three alternating runs of 2 seconds.
[Raw numbers](../benchmarks/results/v0.3.0/routing.json).

| Models | Decision record | P50 ms, before | after | CPU ms/request, before | after | Database ms/request, before | after |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 0.6 kB | 59 (57 to 75) | 59 (59 to 65) | 1.4 | 1.4 | 1.2 | 1.2 |
| 5 | 2.3 kB | 66 (61 to 77) | 69 (60 to 89) | 1.7 | 2.0 | 1.6 | 2.3 |
| 10 | 4.3 kB | 62 (61 to 77) | 67 (62 to 107) | 1.9 | 1.9 | 1.6 | 1.9 |
| 25 | 10.5 kB | 92 (63 to 110) | 63 (62 to 83) | 3.0 | 2.0 | 3.3 | 1.8 |
| 50 | 20.9 kB | 78 (74 to 97) | 63 (63 to 65) | 3.3 | 2.4 | 2.4 | 1.7 |
| 100 | 41.5 kB | 109 (95 to 109) | 77 (76 to 85) | 5.8 | 3.8 | 3.5 | 2.4 |

Only for 50 and 100 models do the ranges not overlap. Below that the change is within the noise, which was
high in this run. A policy holds at most 50 models; the one of 100 was written into the test database.

| Stage, median ms at 50 clients | 1 model | 50, before | 50, after | 100, before | 100, after |
| --- | ---: | ---: | ---: | ---: | ---: |
| Key, team configuration | 0.4 | 1.0 | 0.5 | 3.6 | 1.0 |
| Rate limit | 0.2 | 0.5 | 0.3 | 1.3 | 0.7 |
| Routing decision, with its Redis read | 0.2 | 0.8 | 0.6 | 2.1 | 1.5 |
| Save the request, reserve the budget | 2.2 | 7.3 | 4.6 | 16.4 | 9.7 |
| Settle the spending | 2.3 | 5.1 | 2.8 | 11.8 | 5.6 |

**The main cause was storage, not routing.** The request record explains the decision with one entry per
model, 21 kB for 50 models, and was written in full twice: before the provider is called and at the end.
Now the second write leaves it alone unless the decision has changed.

Inside the decision, timed alone (`make bench-routing`), in microseconds:

| Models | Signals from Redis | Filter by capability, limits and price | Score and sort | Write as JSON |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 72 | 0.2 | 0.1 | 7 |
| 10 | 144 | 4 | 0.4 | 60 |
| 50 | 426 | 21 | 2 | 294 |
| 100 | 756 | 16 to 41 | 4 | 608 |

Capabilities and prices are resolved when a team's configuration is loaded, not per request, and
the number of database statements does not depend on the policy.

Reading the state of a provider once instead of once per model was tried. It took a quarter off the Redis
time for models that share a deployment, but nothing measurable off a request, so it was left out.
Worth trying later: storing only the ranked models and a count of the others, and that Redis change
if Redis becomes the limit.

### Model lists

In the control plane, from a local server without delay:

| Models in the list | Connection check | Refresh, with saving |
| ---: | ---: | ---: |
| 10 | 10 (9 to 11) ms | 18 (17 to 23) ms |
| 100 | 13 (13 to 13) ms | 41 (38 to 49) ms |
| 1,000 | 68 (63 to 72) ms | 303 (242 to 427) ms |
| 5,000 | 334 (288 to 416) ms | 1,496 (1,382 to 1,544) ms |

Four models asked at once, as on the Compare page, each answered in 56 to 57 ms at the median, no slower than one alone.

Not measured: real providers, networks and vendor rate limits.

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
python3 benchmarks/workloads.py --engine rust           # the workloads, about 30 minutes
python3 benchmarks/workloads.py --engine python --levels 1,50
python3 benchmarks/compare.py --old <checkout of the older version>   # about 25 minutes
```

The runner starts its own Compose project (`relay-bench`) and removes it at the end. Stop other
load first: `machine.other_containers` in the results records what else was running.

## Not measured

Real provider latency, the edge proxy's share, several machines or gateway replicas, more than 200
clients, and long runs in which the request log grows large.
