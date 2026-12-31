# Architecture

Relay has three parts: a Rust gateway that runs inference, a Python control plane (dashboard API
and background worker) and a Next.js dashboard. They share PostgreSQL and Redis. Why these choices
were made is in [adr/](adr/), and what each language is responsible for in
[technology stack](technology-stack.md).

## Overview

```mermaid
flowchart LR
  app[Application<br/>OpenAI SDK or relay_sdk] -->|/v1, API key| edge[Edge proxy]
  browser[Browser] -->|session cookie| web[Next.js<br/>dashboard]
  web -->|/api proxy| api[Dashboard API<br/>FastAPI]
  edge --> pipe
  edge -->|everything else| api
  api -->|Playground, Lab, routing preview<br/>private port, signed token| pipe
  subgraph relay [Rust gateway, stateless]
    pipe[Gateway pipeline] --> adapters[Provider adapters]
  end
  api -->|accounts, configuration,<br/>analytics| pg
  pipe -->|limits, breakers, slots,<br/>signals, cache| redis[(Redis)]
  pipe -->|configuration, budgets,<br/>ledger, request log| pg[(PostgreSQL)]
  adapters --> hosted[Hosted APIs<br/>OpenAI, Anthropic, Gemini, Groq,<br/>Mistral, DeepSeek, Together, OpenRouter]
  adapters --> own[Your servers<br/>Ollama, vLLM, LM Studio,<br/>OpenAI-compatible]
  adapters --> sim[Simulated providers]
  worker[Worker] -->|health, reconciliation,<br/>alerts, retention| pg
  worker --> redis
  pipe -.->|metrics| prom[Prometheus] --> graf[Grafana]
  pipe -.->|spans| otel[OTel collector] --> jaeger[Jaeger]
```

| Store | Holds | If it is lost |
| --- | --- | --- |
| PostgreSQL | Accounts, configuration, budgets, reservations, ledger, request log | Relay cannot serve requests |
| Redis | Token buckets, breaker state, concurrency slots, latency and error signals, response cache, live events | Buckets start full, circuits start closed; no money data is lost |
| Gateway process | Configuration snapshots keyed by version, HTTP connection pools | Rebuilt on the next request |
| Dashboard API process | Nothing that lasts | Inference continues; the dashboard, Playground and Lab are unavailable |

## Who owns what

Alembic in `apps/api` is the only thing that changes the schema. The gateway connects as the role
`relay_gateway`, whose privileges are in `apps/api/app/gateway_role.py`.

| Tables | Python | Gateway |
| --- | --- | --- |
| `users`, `sessions`, `team_members`, `invitations`, `audit_logs`, `alert_rules`, `notifications`, `provider_health_events` | reads, writes | no access |
| `discovered_models` | reads, writes | no access |
| `teams`, `providers`, `models`, `model_pricing`, `routing_policies`, `routing_rules`, `rate_limit_policies` | reads, writes | reads |
| `simulations`, `simulation_requests` | reads, writes | no access; the worker asks the private endpoint to decide |
| `semantic_caches` | reads, writes | reads |
| `api_keys` | issues, rotates, revokes | reads; writes `last_used_at` |
| `budgets` | reads, writes | reads and locks |
| `budget_periods`, `budget_reservations`, `usage_ledger` | reads; the reconciler settles orphaned holds; demo data | reserves, settles, posts |
| `gateway_requests`, `provider_attempts`, `circuit_breaker_events` | reads; retention; marks orphans; demo data | writes |

| Redis state | Python | Gateway |
| --- | --- | --- |
| Semantic cache (`sem:*`): answers, embeddings, bytes used | counts and removes | reads, writes |
| Token buckets, concurrency slots, retry budget, response cache | reads for the dashboard | reads, writes |
| Circuit breakers | reads; resets from the dashboard | reads, writes |
| Latency and error signals | reads; health checks | reads, writes |
| Live events | subscribes | publishes |
| Simulated faults | the Lab writes them | reads, for sandbox teams only |
| Login throttling | reads, writes | not used |

With `RELAY_GATEWAY_ENGINE=python`, the Python column also does the gateway's part.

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
  providers ||--o{ discovered_models : lists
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
  tls --> edge[edge :8000]
  edge -->|/v1| gateway[gateway :8080<br/>N replicas]
  edge --> api[api<br/>dashboard API]
  web --> api
  api -->|private :8081| gateway
  gateway --> pg[(PostgreSQL)]
  gateway --> redis[(Redis<br/>noeviction)]
  api --> pg
  api --> redis
  worker[worker] --> pg
  worker --> redis
  gateway -.-> otel[otel-collector] -.-> jaeger[Jaeger]
  prom[Prometheus] -.-> gateway
  prom -.-> api
  prom -.-> worker
  graf[Grafana] -.-> prom
```

Compose publishes ports on 127.0.0.1 only. See [deployment.md](deployment.md).

## Code map

| Path in `apps/gateway/src` | Responsibility |
| --- | --- |
| `http.rs`, `app.rs` | Public and private listeners, authentication, limits on bodies |
| `pipeline/` | The request pipeline: attempts, streams, settlement |
| `routing.rs` | Pure functions: filter, score, order, explain |
| `providers/` | One adapter per wire protocol, presets, outbound policy ([details](architecture/provider-adapters.md)) |
| `state.rs` | Redis: breaker, buckets, slots, retry budget, cache |
| `budgets.rs`, `money.rs` | Reservations, ledger, settlement |
| `snapshot.rs` | Versioned configuration of a team |

| Path in `apps/api/app` | Responsibility |
| --- | --- |
| `api/dashboard/` | HTTP for browser sessions: `/api` |
| `services/inference.py` | Client of the gateway's private port |
| `services/lab.py` | Failover Lab scenarios |
| `api/gateway.py`, `services/gateway.py`, `services/run.py` | The previous engine, for rollback |
| `routing/engine.py` | Pure functions: filter, score, order, explain |
| `providers/` | Presets, connection checks, model lists, adapters of the previous engine |
| `resilience/`, `rate_limiting/` | Breaker, retry rules, retry budget, concurrency, buckets |
| `billing/budgets.py` | Reservations, ledger, settlement |
| `workers/main.py` | Health checks, reconciliation, alerts, retention |
| `observability/` | Logs, metrics, traces |
