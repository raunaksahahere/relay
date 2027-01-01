# Operations

## Daily

`make doctor` says what is wrong and what to do. `make health` lists the services; `make logs`
follows the request path. Logs are JSON with `request_id` and `trace_id` and never contain prompts.

## Health checks

| Address | Means |
| --- | --- |
| `:8000/health/live` | The edge and an engine answer |
| `:8000/health/ready` | The API reaches its stores |
| `:8000/health/gateway` | The gateway reaches its stores |

## Metrics, dashboards and traces

Prometheus scrapes the API, gateway and worker. Grafana (port 3001) has six dashboards: overview,
latency and throughput, provider reliability, failover and breakers, limits and caching, tokens and
cost. Jaeger (port 16686) shows one span per step of a request.

There are no dashboards for PostgreSQL, Redis or process memory, because Relay runs no exporter for
them. Use `docker stats`, `pg_stat_activity` and `redis-cli info`.

## Images and the Responses API

| Metric | Labels |
| --- | --- |
| `relay_api_requests_total` | `endpoint`, `upstream_api` (`chat`, `responses` or `messages`), `status` |
| `relay_image_requests_total` | `endpoint`, `status` |
| `relay_images_sent_total` | `provider`; counts every attempt |
| `relay_reasoning_tokens_total` | `provider`, `model` |
| `relay_guardrail_findings_total` | `kind` of rule, `outcome` |
| `relay_semantic_cache_total` | `result`, `reason` |
| `relay_semantic_cache_stored_total` | `result`: `full` means that `RELAY_SEMANTIC_CACHE_MAX_BYTES` is reached, `outdated` that answers were removed while this one was being written |
| `relay_semantic_cache_embedding_seconds`, `relay_semantic_cache_candidates` | none; time to embed a question, and how many stored ones were compared |

Only the Rust gateway has them. Large bodies are the main use of memory: one gateway holds up to
`RELAY_IMAGE_MEMORY_BYTES` of them and then answers 503 `overloaded`, counted in `relay_overload_rejections_total`. If you raise
the setting, raise the container's `mem_limit` (512 MB) by about four times as much.

The image sets `MALLOC_MMAP_THRESHOLD_=1000000`. Without it glibc keeps the memory of large bodies after use; the gateway then grew to its container limit
([measured](performance.md#images-memory-and-limits)). Set the same if you run the binary without the image.

## Alerts and example objectives

`infrastructure/prometheus/rules.yml` has three rules: a target down, more than 5% of requests
failing, gateway overhead P95 above 250 ms. No Alertmanager is included, so nothing is delivered
until you add one.

Starting points to adjust after you have a few weeks of your own data. They are not measured
availability of Relay.

| Indicator | Example objective |
| --- | --- |
| `success / (success+error+interrupted)` of `relay_requests_total` | 99% over 30 days |
| `relay_gateway_overhead_seconds` P95 | under 250 ms |
| `relay_overload_rejections_total` | 0; otherwise add a replica or raise the limit |

## Capacity

**Replacing containers.** A gateway that is told to stop finishes its requests first, up to `RELAY_GATEWAY_DRAIN_SECONDS`. With one gateway, new requests get 503
`service_unreachable` with `Retry-After: 1` until the new one is up. The edge looks addresses up every second. It never repeats a request, because one that
reached the gateway may have been charged, so a request sent in the moment a replica disappears also gets 503. [Measurements](performance.md#replacing-containers).

The gateway holds no state, so add replicas behind the edge. Limits, breakers and budgets stay
correct across them. PostgreSQL connections are `replicas × RELAY_GATEWAY_DB_POOL_SIZE` plus the
API's and worker's pools. See [performance](performance.md) for what was measured.
