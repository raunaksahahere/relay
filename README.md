<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/logo-dark.svg">
    <img src="docs/logo-light.svg" alt="Relay" height="48">
  </picture>
</p>
<p align="center"><b>One gateway for every language model.</b></p>
<p align="center"><a href="https://github.com/raunaksahahere/relay/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/raunaksahahere/relay/actions/workflows/ci.yml/badge.svg?branch=master"></a> <a href="LICENSE"><img alt="License: Apache 2.0" src="https://img.shields.io/badge/license-Apache%202.0-blue"></a></p>

> **Work in progress.** Relay runs and is tested locally, but it is still being developed: expect
> breaking changes. No hosted provider has been verified against its live API yet.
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

Without Python and Make, or to leave out Grafana, Prometheus and Jaeger: `./relay up --demo`, then `./relay login`
and `./relay test`. See [the relay command](docs/guides/cli.md).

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

`client.responses.create(…)` works the same way, and both take images:
[the Responses API](docs/guides/responses-api.md) · [sending images](docs/guides/images.md) · [the Messages API](docs/guides/messages-api.md) ·
[coding agents](docs/guides/coding-agents.md) · [keys and ceilings](docs/guides/keys-and-ceilings.md).

The [Python client](packages/python-sdk) adds typed cost and provider fields:

```python
from relay_sdk import Relay

with Relay(api_key="relay_sk_...") as client:
    answer = client.chat("relay/auto", [{"role": "user", "content": "Say hello"}])
    print(answer.content, answer.provider, answer.usage.total_tokens, answer.cost)
```

To use real models, open **Providers → Add provider**. A free check tells whether the connection
works, and the provider's own model list is offered to choose from.

| Hosted | Self-hosted | Anything else |
| --- | --- | --- |
| OpenAI, Anthropic, Google Gemini, Groq, Mistral, DeepSeek, Together AI, OpenRouter, Azure OpenAI, Amazon Bedrock | Ollama, vLLM, LM Studio | Any OpenAI-compatible endpoint the operator allows |

[What works with which provider, and how it was tested](docs/provider-capabilities.md) ·
[adding a provider](docs/guides/adding-a-provider.md) · [examples](examples) ·
[API reference](docs/api-reference.md)

![Providers: each deployment with its state, traffic, latency and cost](docs/screenshots/providers.png)

![Simulation: a cheaper policy, what it would save and which requests it could not serve](docs/screenshots/simulation.png)

## From a terminal

The `relay` command is built from the checkout the first time you run `./relay`. After the three commands above (`up --demo`, `login`, `test`):

```bash
./relay models                                   # what this key may call
./relay launch claude --model anthropic-sim/sim-claude-small --preview   # what an agent would be given
./relay launch claude --model anthropic-sim/sim-claude-small -- -p "Say hello"
./relay sessions                                 # that run, then: ./relay sessions <id>
./relay usage --range 24h                        # requests, tokens and cost
./relay whoami                                   # the key's access and what is left of its budget
```

[Claude Code, Codex, OpenCode and pi](docs/guides/coding-agents.md) work the same way. Their own settings are not changed.

A [prompt](docs/guides/prompts.md) is written and published in the dashboard, under **Prompts**, and then run by name:

```python
client.chat.completions.create(
    model="relay/auto",
    messages=[],
    extra_body={"relay": {"prompt": {"name": "support", "version": 1, "variables": {"question": "Why?"}}}},
)
```

To compare versions before anybody gets them, start an [experiment](docs/guides/experiments.md) on the prompt's page: it shows what it can cost at
most before it runs. Budgets for a team, key, project or end user are set under **Budgets**.

## What it does

- **Routing**: priority, cost, latency, balanced or weighted, with [conditions and quotas](docs/guides/routing.md). Every decision can be inspected,
  including why a model was not eligible.
- **Models**: what each can do and costs, with the source of every fact. Relay skips a model that
  cannot serve a request instead of dropping fields.
- **Three APIs**: Chat Completions, the stateless Responses API and Anthropic's Messages API, with images, tools and structured output. Relay
  translates where nothing is lost and refuses the rest.
- **Prompts**: [templates](docs/guides/prompts.md) with versions, labels and rollback, run by name, and [experiments](docs/guides/experiments.md) with a budget.
- **Compare**: one prompt to up to four models side by side, with time and cost.
- **Failover**: classified errors, retries with a retry budget, fallback, and circuit breakers
  shared by all workers.
- **Budgets**: the highest possible cost is reserved before each call, so parallel requests cannot
  overspend. An append-only ledger in integer microdollars is the source of truth.
- **Rate limits**: requests and tokens, per team and key, atomic across workers.
- **Costs**: [what was spent, why it changed and where it is going](docs/guides/costs.md), from the ledger, with recommendations and their evidence.
- **Simulations**: [try a routing policy](docs/guides/simulations.md) on past requests before using it. No provider is called.
- **Semantic cache (experimental)**: optional [answers for similar questions](docs/guides/semantic-cache.md). Off by default and opt-in per request. What it finds depends on your questions: in a test with one embedding model it found none of 161 paraphrases. Observe before serving.
- **Sessions**: requests of one task, project or end user [in order, with their spending](docs/guides/sessions.md).
- **Guardrails**: optional [rules](docs/guides/guardrails.md) that redact or block sensitive data, words, tools and links.
- **Tools**: optional [MCP servers, web search and PDF text](docs/guides/tools.md), approved by the operator and granted one by one.
- **Observability**: searchable request log with timelines, Prometheus metrics, seven Grafana
  dashboards, OpenTelemetry traces, alerts.
- **Teams**: four roles, scoped and rotating keys, invitations, audit log, encrypted credentials.
- **Local models**: Ollama, vLLM or LM Studio, and a policy that forbids sending prompts anywhere else.

| | |
| --- | --- |
| ![Budgets](docs/screenshots/budgets.png) | ![Why a request was routed as it was](docs/screenshots/request-detail.png) |
| ![Routing policies](docs/screenshots/routing.png) | ![Playground](docs/screenshots/playground.png) |
| ![Comparing two models](docs/screenshots/compare.png) | ![Analytics](docs/screenshots/analytics.png) |
| ![Trying a guardrail on a sample](docs/screenshots/guardrails.png) | ![Failover Lab](docs/screenshots/failover-lab.png) |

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
  app[Application<br/>OpenAI SDK, relay_sdk] --> edge[Edge proxy]
  browser[Browser] --> web[Dashboard<br/>Next.js]
  edge -->|inference: /v1| gw[Gateway<br/>Rust]
  edge -->|everything else| api
  web -->|management: /api| api[Control plane<br/>FastAPI]
  api -->|Playground, Lab| gw
  gw --> providers[Hosted APIs, your own<br/>model servers, simulated]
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

- 0.6.0 is as fast as 0.5.0 and needs no measurably different CPU per request; streams of many short chunks need a little less. The semantic cache adds one embedding to each question it
  looks up ([figures](docs/performance.md#060-against-050)).
- 0.5.0 uses a little more CPU per request than 0.4.0. Up to 50 clients it is as fast; under more load it serves fewer requests per second
  ([figures](docs/performance.md#050-against-040)).
- 0.4.0 is as fast as 0.3.0 within the variation between runs. A Responses request is as fast as a chat request; an image
  of 200 KB adds about 2 ms of CPU.

The chart and the first figures are from 0.2.0. `make benchmark` repeats them. Method and limits: [performance.md](docs/performance.md).

## Tests

| Suite | Result on 2027-01-01 |
| --- | --- |
| Rust gateway, unit tests | 74 passed, 2 run by hand only |
| The `relay` command | 26 passed, and 13 more against a real server |
| Backend on the Rust gateway, against real PostgreSQL and Redis | 986 passed, 26 skipped (live, or for the Python engine only) |
| Backend on the Python engine | 532 passed, 480 skipped (what this engine does not have, and live) |
| Python client | 28 passed |
| Dashboard units | 81 passed |
| End to end in Chromium | 43 passed |
| Live Ollama `qwen3:4b`: chat and Responses, with tools and structured output | 3 passed |
| Live Ollama `nomic-embed-text`: embeddings and the semantic cache | 4 passed |
| Live Ollama `qwen3-vl:2b`: images on both endpoints | 4 passed with 0.4.0, not repeated |

```bash
make setup          # dependencies
make test-services  # throwaway PostgreSQL and Redis
make test           # lint, types and all suites except E2E; needs Rust 1.98
make test-e2e       # against the stack from make demo
```

## Limitations

- **No hosted provider is verified live.** The adapters are tested against servers that replay the
  documented formats, because no keys were available. Ollama was tested against a real server; vLLM and
  LM Studio were not.
- Prices and capabilities of known models were read on 2026-12-28 and change with a release, not by
  themselves. Check prices against your contract.
- The Responses API is stateless: no stored responses, conversations, built-in tools or background runs. Images are inline PNG
  or JPEG as input. No audio or files. Unsupported fields are refused.
- Relay does not check structured output against the schema, never runs a tool because a model asked for it, and does not run code.
- `relay launch` was tried with the released Claude Code, Codex, OpenCode and pi against simulated models, never against a real one.
- Azure OpenAI takes resource keys and Amazon Bedrock takes Bedrock API keys. Entra ID, managed identity, SigV4 and IAM roles are not supported.
- Guardrails find patterns, not meaning.
- What an image costs before a call is a documented formula for Anthropic, but only an upper bound for OpenAI and Gemini.
- Input tokens are estimated before a call. If a provider counts more, a budget can be exceeded by
  the difference.
- One region. Run with Docker Compose on one machine; not deployed to a public cloud.
- No single sign-on, multi-factor authentication or email.

**Next**: budget slices leased to workers to remove row contention, a partitioned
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
