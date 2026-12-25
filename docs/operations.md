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

The gateway holds no state, so add replicas behind the edge. Limits, breakers and budgets stay
correct across them. PostgreSQL connections are `replicas × RELAY_GATEWAY_DB_POOL_SIZE` plus the
API's and worker's pools. See [performance](performance.md) for what was measured.
