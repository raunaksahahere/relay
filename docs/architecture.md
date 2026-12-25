# Architecture

Relay is a modular monolith: one Python image runs as the API and as a background worker, next to
a Next.js web application, PostgreSQL and Redis. Why these choices were made is in [adr/](adr/).

## Overview

```mermaid
flowchart LR
  app[Application<br/>OpenAI SDK or relay-sdk] -->|/v1, API key| api
  browser[Browser] -->|session cookie| web[Next.js<br/>dashboard]
  web -->|/api proxy| api
  subgraph relay [API workers, stateless]
    api[FastAPI] --> pipe[Gateway pipeline]
    pipe --> adapters[Provider adapters]
  end
  pipe -->|limits, breakers, slots,<br/>signals, cache| redis[(Redis)]
  pipe -->|configuration, budgets,<br/>ledger, request log| pg[(PostgreSQL)]
  adapters --> openai[OpenAI]
  adapters --> anthropic[Anthropic]
  adapters --> ollama[Ollama]
  adapters --> sim[Simulated providers]
  worker[Worker] -->|health, reconciliation,<br/>alerts, retention| pg
  worker --> redis
  api -.->|metrics| prom[Prometheus] --> graf[Grafana]
  api -.->|spans| otel[OTel collector] --> jaeger[Jaeger]
```

| Store | Holds | If it is lost |
| --- | --- | --- |
| PostgreSQL | Accounts, configuration, budgets, reservations, ledger, request log | Relay cannot serve requests |
| Redis | Token buckets, breaker state, concurrency slots, latency and error signals, response cache, live events | Buckets start full, circuits start closed; no money data is lost |
| API process | Configuration snapshots keyed by version, HTTP connection pools | Rebuilt on the next request |

## A successful request

```mermaid
sequenceDiagram
  autonumber
  participant C as Client
  participant G as Gateway
  participant R as Redis
  participant P as PostgreSQL
  participant M as Provider
  C->>G: POST /v1/chat/completions
  G->>P: Find key by prefix, read config version
  G->>G: Validate the body, estimate tokens
  G->>R: Debit all token buckets, or none
  G->>R: Look in the cache, if allowed
  G->>R: Read breaker, latency and error signals
  G->>G: Filter and rank the candidates
  G->>R: Ask the breaker, take a concurrency slot
  G->>P: Store the request and reserve the maximum cost
  G->>M: Call with a timeout
  M-->>G: Answer and usage
  G->>P: Post the ledger entry, settle the reservation
  G->>R: Free the slot, record the outcome, return unused tokens
  G->>P: Store the final record and its attempts
  G-->>C: Answer with X-Relay-* headers
```

## Failover

```mermaid
sequenceDiagram
  participant G as Gateway
  participant B as Breaker (Redis)
  participant P as PostgreSQL
  participant A as Provider A
  participant S as Provider B
  G->>B: May I call A?
  B-->>G: Yes (generation 7)
  G->>P: Reserve for attempt 1
  G->>A: Call
  A--xG: HTTP 503
  G->>P: Release: 5xx is not billed
  G->>B: Failure (generation 7)
  Note over G: Retry A only if the failure is safe to repeat<br/>and the retry budget allows it
  G->>B: May I call B?
  B-->>G: Yes
  G->>P: Reserve for attempt 2
  G->>S: Call
  S-->>G: Answer
  G->>P: Settle attempt 2
```

After a timeout, attempt 1 is charged in full as `unknown` instead of released, because A may
have done the work. For a stream, this sequence ends with the first piece of text: from then on
the provider is fixed.

## Distributed rate limiting

```mermaid
flowchart TD
  r[Request: 1 request, N estimated tokens] --> lua
  subgraph lua [One Lua call, atomic in Redis]
    t[Read the time from Redis] --> refill[Refill every bucket<br/>min of burst and level + elapsed × rate]
    refill --> enough{Does every bucket<br/>hold enough?}
    enough -->|yes| debit[Debit all]
    enough -->|no| none[Debit none,<br/>compute the wait]
  end
  debit --> go[Continue]
  none --> reject[429, Retry-After]
  go --> done[After the answer:<br/>return or charge the difference to the real usage]
```

Buckets exist for the team and the key, each for requests and tokens, and optionally for the whole
installation.

## Budget reservation

```mermaid
stateDiagram-v2
  [*] --> active: conditional UPDATE<br/>spent + reserved + amount ≤ limit
  [*] --> refused: no row updated → 402
  active --> settled: usage known,<br/>ledger entry posted
  active --> released: not billed<br/>(5xx, connection refused)
  active --> settled: worker died → reconciler<br/>charges it as unknown
```

The hold, the counter and the ledger entry change in one transaction. The ledger has a unique
key on (request, attempt), so settling twice has no effect.

## Circuit breaker

```mermaid
stateDiagram-v2
  [*] --> Closed
  Closed --> Open: threshold of consecutive failures
  Open --> HalfOpen: open period over,<br/>next request asks
  HalfOpen --> Closed: enough probes succeed
  HalfOpen --> Open: a probe fails
```

Each transition raises a generation number, and results from an older generation are ignored. A
slow failure from before the circuit opened therefore cannot reopen a recovered circuit.

## Data model

```mermaid
erDiagram
  users ||--o{ team_members : joins
  teams ||--o{ team_members : has
  users ||--o{ sessions : opens
  teams ||--o{ invitations : sends
  teams ||--o{ api_keys : owns
  teams ||--o{ providers : configures
  providers ||--o{ models : offers
  models ||--o{ model_pricing : "priced by version"
  teams ||--o{ routing_policies : defines
  routing_policies ||--o{ routing_rules : orders
  models ||--o{ routing_rules : "used in"
  teams ||--o{ rate_limit_policies : limits
  teams ||--o{ budgets : sets
  api_keys |o--o{ budgets : "may scope"
  budgets ||--o{ budget_periods : "one per window"
  budget_periods ||--o{ budget_reservations : holds
  teams ||--o{ gateway_requests : logs
  gateway_requests ||--o{ provider_attempts : contains
  teams ||--o{ usage_ledger : "is charged in"
  teams ||--o{ alert_rules : watches
  alert_rules ||--o{ notifications : raises
  providers ||--o{ provider_health_events : records
  providers ||--o{ circuit_breaker_events : records
  teams ||--o{ audit_logs : audits
```

The ledger refers to requests by ID without a foreign key, because it outlives the request log.

## Deployment

```mermaid
flowchart TB
  user((Users)) --> tls[TLS proxy<br/>yours to provide]
  tls --> web[web :3000]
  tls --> api[api :8000<br/>N workers × M containers]
  web --> api
  api --> pg[(PostgreSQL)]
  api --> redis[(Redis<br/>noeviction)]
  worker[worker] --> pg
  worker --> redis
  api -.-> otel[otel-collector] -.-> jaeger[Jaeger]
  prom[Prometheus] -.-> api
  prom -.-> worker
  graf[Grafana] -.-> prom
```

Compose publishes ports on 127.0.0.1 only. See [deployment.md](deployment.md).

## Code map

| Path in `apps/api/app` | Responsibility |
| --- | --- |
| `api/gateway.py`, `api/dashboard/` | HTTP: `/v1` for keys, `/api` for browser sessions |
| `services/gateway.py`, `services/run.py` | The request pipeline and its state |
| `routing/engine.py` | Pure functions: filter, score, order, explain |
| `providers/` | One adapter per provider behind a common contract |
| `resilience/`, `rate_limiting/` | Breaker, retry rules, retry budget, concurrency, buckets |
| `billing/budgets.py` | Reservations, ledger, settlement |
| `workers/main.py` | Health checks, reconciliation, alerts, retention |
| `observability/` | Logs, metrics, traces |
