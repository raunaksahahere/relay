<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/logo-dark.svg">
    <img src="docs/logo-light.svg" alt="Relay" height="48">
  </picture>
</p>
<p align="center"><b>One gateway for every language model.</b></p>
<p align="center"><a href="https://github.com/raunaksahahere/relay/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/raunaksahahere/relay/actions/workflows/ci.yml/badge.svg?branch=master"></a> <a href="LICENSE"><img alt="License: Apache 2.0" src="https://img.shields.io/badge/license-Apache%202.0-blue"></a></p>

> **Work in progress.** Relay runs and is tested locally, but it is still being developed: expect
> breaking changes. The OpenAI and Anthropic adapters have not been verified against the live APIs.
> See [Limitations](#limitations).

Relay is a self-hosted, OpenAI-compatible gateway for language models. Applications call one
endpoint; Relay picks a provider, recovers when it fails, enforces rate limits and hard budgets
across all workers, and records what every request did and cost.

![Overview: request volume, latency, spending, provider status and gateway health](docs/screenshots/overview.png)

## Try it

Needs Docker, Python 3 and Make. No provider keys: the demo uses simulated providers.

```bash
git clone https://github.com/raunaksahahere/relay.git
cd relay
make demo
```

Open <http://localhost:3000> and choose **Launch demo**. Start with the **Failover Lab**: break a
provider and watch the request take another path. Everything except the providers is the real code.

| | |
| --- | --- |
| Dashboard | <http://localhost:3000> |
| API and its reference | <http://localhost:8000/docs> |
| Grafana, Prometheus, Jaeger | ports 3001, 9090, 16686 |

`make down` stops it, `make doctor` says what is wrong, `make help` lists all commands.

![Failover Lab: the primary times out and a second provider answers](docs/screenshots/failover-lab.png)

## Use it

Only the base URL and the key change:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="relay_sk_...")
answer = client.chat.completions.create(
    model="relay/auto",
    messages=[{"role": "user", "content": "Say hello"}],
    max_tokens=100,
)
```

The [Python client](packages/python-sdk) adds typed cost and provider fields:

```python
from relay_sdk import Relay

with Relay(api_key="relay_sk_...") as client:
    answer = client.chat("relay/auto", [{"role": "user", "content": "Say hello"}])
    print(answer.content, answer.provider, answer.usage.total_tokens, answer.cost)
```

To use real models, open **Providers**, store an OpenAI or Anthropic key or set the address of an
Ollama server, and put the models into a routing policy. More in [examples/](examples) and the
[API reference](docs/api-reference.md).

## What it does

- **Routing**: priority, cost, latency, balanced or weighted. Every decision can be inspected,
  including why a model was not eligible.
- **Failover**: classified errors, retries with a retry budget, fallback, and circuit breakers
  shared by all workers.
- **Budgets**: the highest possible cost is reserved before each call, so parallel requests cannot
  overspend. An append-only ledger in integer microdollars is the source of truth.
- **Rate limits**: requests and tokens, per team and key, atomic across workers.
- **Observability**: searchable request log with timelines, Prometheus metrics, six Grafana
  dashboards, OpenTelemetry traces, alerts.
- **Teams**: four roles, scoped and rotating keys, invitations, audit log, encrypted credentials.
- **Local models**: Ollama, and a policy that forbids sending prompts anywhere else.

| | |
| --- | --- |
| ![Budgets](docs/screenshots/budgets.png) | ![Why a request was routed as it was](docs/screenshots/request-detail.png) |
| ![Routing policies](docs/screenshots/routing.png) | ![Playground](docs/screenshots/playground.png) |
| ![Analytics](docs/screenshots/analytics.png) | ![Grafana](docs/screenshots/grafana.png) |

## Technology & Architecture

Relay separates serving requests from managing them. A Rust gateway answers `/v1`; a Python
control plane owns accounts, configuration and the database schema; a TypeScript dashboard sits on
top; and Lua scripts inside Redis keep shared limits consistent across replicas.

| Language | Primary responsibility | Key technologies | Why it is used |
| --- | --- | --- | --- |
| [Rust](apps/gateway) | Inference: authentication, routing, provider calls, streaming, limits, budgets | Tokio, Axum, reqwest, SQLx | Low CPU and memory per request, many concurrent connections |
| [Python](apps/api) | Control plane, analytics, background jobs, migrations, [client library](packages/python-sdk), rollback engine | FastAPI, Pydantic, SQLAlchemy, Alembic | Business logic that changes often |
| [TypeScript](apps/web) | Dashboard, Playground, Failover Lab | Next.js, React, TanStack Query, Tailwind | Typed interactive screens |
| [Lua](apps/api/app/lua) | Rate limits, circuit breakers, concurrency slots, routing signals | Redis scripts, shared by both engines | Read, decide and write as one atomic step |

```mermaid
flowchart LR
  app[Application<br/>OpenAI SDK, relay-sdk] --> edge[Edge proxy]
  browser[Browser] --> web[Dashboard<br/>Next.js]
  edge -->|inference: /v1| gw[Gateway<br/>Rust]
  edge -->|everything else| api
  web -->|management: /api| api[Control plane<br/>FastAPI]
  api -->|Playground, Lab| gw
  gw --> providers[OpenAI, Anthropic,<br/>Ollama, simulated]
  subgraph state [Shared state]
    redis[(Redis<br/>runs Lua scripts)]
    pg[(PostgreSQL)]
  end
  gw --> state
  api --> state
  worker[Worker, Python<br/>background jobs] --> state
  gw & api & worker -.-> obs[Metrics and traces]
```

An API request never calls Python. Dashboard requests are authorised by Python first, then run in
the same Rust pipeline. More: [how Relay uses each language](docs/technology-stack.md).

`authenticate → validate → rate limit → cache → route → (breaker → slot → reserve → call)* → settle`

Requests run in the Rust gateway. Python manages accounts, configuration, analytics and background
jobs, and can stop without stopping `/v1`. The previous Python engine is still included for
rollback: set `RELAY_GATEWAY_ENGINE=python` in `.env` and run `make up`.

How it handles the hard cases:

- **Parallel requests and one budget.** The limit check and the reservation are one conditional
  UPDATE. A crash leaves a reservation that a background job settles exactly once.
- **Was that timeout billed?** Unknown, so Relay does not retry it on the same provider and keeps
  the full reservation, marked as `unknown`.
- **Failures in the middle of a stream.** Relay can switch providers until the first text is sent.
  Afterwards it ends the stream with an explicit error instead of splicing two answers.
- **Late results and circuit breakers.** Each state has a generation, so an old failure cannot
  reopen a recovered circuit.

[Architecture and diagrams](docs/architecture.md) · [System design](docs/system-design.md) ·
[Decisions](docs/adr) · [Security](docs/security.md)

Also used: PostgreSQL 18, Redis 7, OpenTelemetry, Prometheus, Grafana, Jaeger, Docker Compose and
GitHub Actions.

## Measured performance

One laptop (Ryzen 5 5600H) runs the load generator, the gateway, PostgreSQL and Redis. The gateway
may use four CPUs, and the simulated provider takes 50 ms.

![Throughput and P95 latency of the Rust and the Python engine](benchmarks/results/engines.svg)

- About 7 ms added at one client, and 1,400 to 1,750 requests per second at 200, depending on the
  run. The Python engine it replaced adds 12 ms and stops under 400.
- 1.3 to 1.5 ms of CPU per plain chat request and at most 33 MiB of memory, against 8 to 13 ms and
  420 MiB. Under the tool, schema and embedding loads memory stayed under 100 MiB.
- 100 parallel clients on a hard $0.01 budget spent $0.00999, and the counter matched the ledger.
- One budget shared by all requests is the limit: about 300 to 500 requests per second, set by PostgreSQL.

`make benchmark` repeats it. Method and limits: [performance.md](docs/performance.md).

## Tests

| Suite | Result on 2026-12-28 |
| --- | --- |
| Rust gateway, unit tests | 16 passed |
| Backend on the Rust gateway, against real PostgreSQL and Redis | 392 passed, 3 skipped (2 live, 1 Python-only) |
| Backend on the Python engine | 320 passed, 75 skipped (73 Rust-only, 2 live), 89% coverage |
| Python client | 18 passed |
| Dashboard units | 34 passed |
| End to end in Chromium | 17 passed |
| Live Ollama `qwen3:4b`: chat, tools, structured output | passed on both engines |

```bash
make setup          # dependencies
make test-services  # throwaway PostgreSQL and Redis
make test           # lint, types and all suites except E2E; needs Rust 1.98
make test-e2e       # against the stack from make demo
```

## Limitations

- **OpenAI and Anthropic are not verified live.** Their adapters are tested against wire-format
  fixtures, because no keys were available. Ollama was tested against a real server.
- Text only: no images or audio, and no Responses API. Unsupported fields are refused.
- Relay does not check structured output against the schema, and never runs tools.
- Of the catalogued OpenAI models, only `gpt-6-luna` can take tools through Chat Completions.
- Input tokens are estimated before a call. If a provider counts more, a budget can be exceeded by
  the difference.
- One region. Run with Docker Compose on one machine; not deployed to a public cloud.
- No single sign-on, multi-factor authentication or email.

**Next**: the OpenAI Responses API, budget slices leased to workers to remove row contention, a partitioned
request log, single sign-on.

## Run it for real

Read [production readiness](docs/production-readiness.md) first, then
[deployment](docs/deployment.md), [configuration](docs/configuration.md),
[operations](docs/operations.md) and [backup and restore](docs/backup-and-restore.md).

## Repository

```
apps/gateway          The gateway: /v1 and its request pipeline (Rust)
apps/api              Dashboard API, worker, schema, previous engine (Python)
apps/web              Dashboard, landing page, in-app docs
packages/python-sdk   Python client
examples              Runnable programs, including the official OpenAI SDK
benchmarks            Load tests and results
infrastructure        Edge proxy, Prometheus, Grafana, OpenTelemetry
docs                  Architecture, decisions, operations
```

[All documentation](docs/README.md) · [troubleshooting](docs/troubleshooting.md)

## Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) · [changelog](CHANGELOG.md) · [security policy](SECURITY.md) ·
[code of conduct](CODE_OF_CONDUCT.md)

## License

[Apache License 2.0](LICENSE). Copyright 2026 raunaksahahere.
