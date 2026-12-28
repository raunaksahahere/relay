# System design

This explains the behaviour that is easy to get wrong. Diagrams are in
[architecture.md](architecture.md), measurements in [performance.md](performance.md).

## Order of the pipeline

`authenticate → validate → rate limit → cache → route → (breaker → slot → reserve → call)* → settle`

- Limits come before the cache, so cached answers count as requests. Otherwise a client could
  use the cache to get around its limit.
- The budget is reserved per attempt and last, directly before the call. A request that is
  refused earlier never touches a budget row.
- The request is stored in the same transaction as the reservation. A crash leaves a visible
  record.

## Routing

Candidates are filtered, then ranked. Every excluded model keeps its reason, which the request
inspector shows. Filters: provider or model disabled, no credential, no price, `local_only`,
streaming, temperature or stop not supported, output or context limit, circuit open, last health
check failed.

| Strategy | Order |
| --- | --- |
| `priority` | As listed |
| `lowest_cost` | Estimated maximum cost of this request |
| `lowest_latency` | Recent latency from real traffic |
| `balanced` | Weighted mean of cost, latency, error rate and availability, each scaled to 0..1 |
| `weighted_round_robin` | In proportion to weights, with the turn counted in Redis |

With fewer than five samples, latency is blended with the median of the others, so a new provider
gets traffic but one lucky sample does not decide. The rest of the ranking is the fallback order.

## Which failures are repeated

An adapter sets `may_have_executed` on each error. It decides both retry safety and billing.

| Failure | Same provider | Next provider | Charge | Counts for the breaker |
| --- | --- | --- | --- | --- |
| 5xx, connection refused | Yes, full-jitter backoff | Yes | none | Yes |
| Provider rate limit | Only after a short Retry-After | Yes | none | No |
| Timeout, connection lost | No | Unless the policy forbids it | full reservation, `unknown` | Yes |
| Wrong credentials | No | Yes | none | No |
| Invalid request, content policy | No | No | none | No |
| Stream breaks after text was sent | No | No | what arrived, `estimated` | Yes |

A **retry budget** per team caps retries at 20% of recent requests, with a floor of 20 per ten
seconds. In an outage, retries therefore cannot multiply the load.

**At most one answer, not exactly one execution.** After a timeout and a fallback, both providers
may have done the work. The client gets one answer, and both attempts are accounted for. Set
`fallback_on_timeout=false` on a policy where that is not acceptable.

## Streaming

Relay waits for the first event with content before it sends response headers. Until then it can
retry and fall back as usual. Afterwards a different model would continue a different answer, so a
failure ends the stream with an SSE error event (`stream_interrupted`) and no `[DONE]`. The policy
deadline covers the time to the first content; then an idle timeout and a maximum duration apply.
If the client disconnects, the upstream call is cancelled and what was produced is charged.

## Money

- Amounts are integer microdollars. Prices are versioned; each ledger entry records the version.
- The reservation is the estimated input (one token per two bytes, deliberately high) plus
  `max_tokens` at the output price.
- `usage_ledger` is the source of truth. Dashboards, budgets and alerts are derived from it.
- Status: `metered` (usage from the provider), `estimated` (broken stream), `unknown` (may have
  been billed; the full reservation is kept).

**How a budget can still be exceeded.** The guard is exact for reservations. A provider that
reports more input tokens than Relay's estimate costs more than was reserved, and the ledger
records the truth. That is possible for text with less than two bytes per token.

**When an affordable request is refused.** What is reserved is the most a request can cost, so close to the limit
`budget_exceeded` can hit a request whose real price would have fitted:

- Text is counted as one token per two bytes; English needs about half of that.
- `max_tokens` is reserved in full, also when the answer is short. Setting it lower helps most.
- OpenAI may write a prompt of 1,024 tokens or more to its cache at 125% of the input price. That is reserved, and only charged if it happened.
- [Images](guides/images.md#what-they-cost) on OpenAI and Gemini are reserved at an upper bound.
- Other requests in flight hold their reservations until they end.

**After a crash.** A reservation expires after the deadline plus a grace period. The reconciler
then charges it in full as `unknown`. If the original worker settles late, the unique key on
(request, attempt) makes one of the two a no-op. Without any budget there is no reservation, so
such a request is marked `orphaned` but has no ledger entry.

## Rate limits

Token buckets in one Lua script: check all, debit all or none, on Redis time. Tokens are debited as
estimate plus `max_tokens` and corrected later. A correction can leave debt, capped at one bucket.
A request larger than the bucket gets `request_exceeds_token_limit` without Retry-After, because
waiting would not help.

## Configuration

Each change raises `teams.config_version` in its own transaction. The query that authenticates a
request also reads this version, so a worker with an older snapshot reloads it. Changes apply to
the next request on every worker without any messages between them.

## Cache

Off by default. The key covers team, configuration version, model, messages and all parameters.
Only requests with temperature 0 are cached, or those with `relay.cache = "use"`. Streams are
replayed from cached text. A hit costs nothing and is not in the ledger; `saved_micro` is an
estimate kept apart from spending. Stored answers are prompt-derived data: they live in Redis for
the configured time.

## When dependencies fail

| Down | Effect |
| --- | --- |
| Redis | 503 `rate_limiter_unavailable`. With `RELAY_RATE_LIMIT_FAIL_MODE=open`, requests pass without limits, shared breakers or concurrency caps; budgets still hold |
| PostgreSQL | 503: neither keys nor budgets can be checked |
| Dashboard API | `/v1` continues. The dashboard, Playground and Lab are unavailable |
| Gateway | 503 on `/v1`, in the Playground and the Lab. The dashboard works. Nothing falls through to the Python engine |
| Worker | Requests continue. Health, alerts, retention and reconciliation wait |
| Collector, Prometheus | No effect on requests |
| Too many requests at once | 503 `overloaded` beyond `RELAY_GATEWAY_MAX_IN_FLIGHT` |

A PostgreSQL that hangs is given up on after ten seconds; a connection that cannot be opened,
after three. If the answer to a commit is lost, the hold stays until the reconciler has settled it.

## Bounds on clients

A body has to arrive within 30 seconds (408 otherwise). A client that reads a stream too slowly is
disconnected and charged like any other that leaves. A stored credential that cannot be decrypted
counts as wrong credentials, so the next provider is tried.

## Background work

Each job runs under a PostgreSQL advisory lock, so any number of workers can run and each job has
one leader at a time.

## Limits of this design

- A request of a team with **no budget** whose gateway dies during the provider call is marked
  `orphaned` and gets no ledger entry, although the provider may have billed it. With a budget, the
  hold is charged by the reconciler. Set a budget where that matters.
- A budget is one row per period, and every request of its team locks it briefly. This caps
  throughput per budget; see [performance.md](performance.md).
- Lua scripts touch several keys. Redis Cluster would need hash tags per team.
- There is one region. Splitting budgets across regions would need sub-allocations.
- The request log is one table. At high volume it should be partitioned by time.
