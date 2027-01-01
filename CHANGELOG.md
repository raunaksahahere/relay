# Changelog

## Unreleased: 0.6.0

Progress: [docs/releases/v0.6.0.md](docs/releases/v0.6.0.md). How to upgrade: [docs/upgrading.md](docs/upgrading.md#to-060).

### Added
- [Costs](docs/guides/costs.md) in Analytics: spending by ten dimensions that reconciles with the ledger, what changed and why, unusual days, recommendations with their evidence, and a
  forecast, which is withheld when past spending supports none.
- [Simulations](docs/guides/simulations.md): replay a routing policy on past requests, without calling a provider, and see what it would cost if other models wrote less or more. New key scope `simulate`, which no existing key has.
- **Experimental:** [semantic cache](docs/guides/semantic-cache.md) for similar questions. Off until a team allows it for an alias and a request sends `relay.semantic_cache: true`.
  It finds few paraphrases: observe first. Once answers are removed, no request that arrived before brings them back.
  Settings `RELAY_SEMANTIC_CACHE` and `RELAY_SEMANTIC_CACHE_MAX_BYTES`, header `X-Relay-Semantic-Cache`, four Prometheus metrics.
- `relay costs`, `relay forecast`, `relay cache` and `relay simulate`; `semantic_cache=` in the Python client.
- `make test-live EMBED=nomic-embed-text`: a real local embedding model through the gateway and the semantic cache, and [how often it is wrong](docs/guides/semantic-cache.md#how-often-it-is-wrong).
- Demo data with a cost spike and an observing semantic cache.

### Changed
- `lowest_latency`: models that are equally fast keep the order of the policy. Before, the last digit of a sum decided.
- Streamed chat answers need less CPU when they come in many short chunks. The bytes are the same.
- Cost reports are stopped after 60 seconds (`report_timeout`). The page says when it was calculated and no longer asks again on every return to the tab.
- Revoking a key starts a new version of the team's configuration, so no cache answers with what the key brought in.

### Fixed
- A key that signs itself out also starts a new configuration version.
- The cap of 20 stored refusals a second covers every request refused before reaching a provider, not only rate limits.
- One deployment with an unreadable credential no longer stops model discovery for the others, nor one team the other teams' alerts.
- `make restore` loads the dump into a second database before replacing the live one, so a broken dump leaves the data as it was. It needs disk room for both.
- `relay` reports an error for a successful status with an unreadable body.
- Dashboard: switching teams starts with fresh pages; deleting an experiment asks first; days are shown as UTC days; a failed chart
  query shows an error; keyboard access to scroll areas, underlined links and complete button names.

## 0.5.0

Progress: [docs/releases/v0.5.0.md](docs/releases/v0.5.0.md).

### Added
- The [`relay` command](docs/guides/cli.md): set up, start, examine and stop an installation, sign in through the browser, read
  providers, models and usage, and send a first request. Built from the checkout by `./relay`, without a local compiler if there is none.
- **Get started** in the dashboard, which recognises the first real request, and a page that approves terminal sign-ins.
- [`POST /v1/messages`](docs/guides/messages-api.md) and `count_tokens`: Anthropic's Messages API. Unchanged for Anthropic models, translated
  for others where nothing is lost. API keys are also accepted in `x-api-key`.
- [`relay launch`](docs/guides/coding-agents.md) starts Claude Code, Codex, OpenCode or pi through Relay, without touching their configuration.
  Tried with their releases of December 2026 against simulated models.
- [Sessions, projects and end users](docs/guides/sessions.md): requests grouped by headers, a page with the course of each session, and spending
  by project and end user. End users are stored as digests.
- [Imported usage](docs/guides/imported-usage.md): totals of other tools from a CSV or JSONL file, kept apart from the ledger. New key scope `import`.
- A read-only [MCP server](docs/guides/mcp.md) at `/mcp`, off until a team turns it on.
- Providers: [Azure OpenAI](docs/providers/azure-openai.md) and [Amazon Bedrock](docs/providers/bedrock.md), tested against their documented format,
  not live. Allowlist entries may hold a `*` for one part of a host name; such names must lead to public addresses.
- `make check-presets` checks provider presets; a [guide](docs/guides/adding-a-preset.md) for contributors.
- [Prompt templates](docs/guides/prompts.md) with final versions, typed variables, labels, rollback and splits, run by name with
  `relay.prompt` on every text endpoint and from the SDK (`prompt=`). New key scope `prompts`.
- [Experiments](docs/guides/experiments.md): versions of a prompt against fixed models, with an estimate, a budget, schema checks and ratings.
- [Keys and ceilings](docs/guides/keys-and-ceilings.md): keys tied to a project or an end user, budgets for projects and for each end user, and
  short-lived keys made by a key with the new scope `keys`. `relay launch` gives each agent one of its own. The page of a provider says how many
  keys can call each model directly.
- [Tools and documents](docs/guides/tools.md): MCP servers and a search engine that the operator approved, granted tool by tool with a daily quota, and text from PDF
  files. Off by default.
- [Policy files](docs/guides/policy-files.md): routing, guardrails, limits and budgets as one JSON file, with a preview of what an import changes, and revisions to go
  back to.
- [Guardrails](docs/guides/guardrails.md): rules that find, redact or block sensitive data, words, tools, links and images in requests and answers, with a preview.
  Off until you add one.
- [Routing](docs/guides/routing.md): conditions on the models of a policy, and requests and tokens per minute of a provider, beyond which the next
  model serves.
- `relay sessions`, `relay request` and `relay import-usage`. A Playground conversation is a session.
- Prices for cached input of Claude models, and Anthropic's higher prices for writing to its cache.
- `/api/client`: read access for API keys with the new scope `read`. No existing key has it.

### Changed
- A team has at most 20 guardrail rules.
- On a model that is not reached through Anthropic's API, a tool result marked as an error is passed on as text that begins `Error:`.
- `/v1/responses` accepts `prompt_cache_key` and `client_metadata`, and neither stores nor forwards them.

### Fixed
- A request cut off after reasoning was estimated without the reasoning that came before the first word, or that Ollama sent although told not to.
- A key limited to `a/model` could use the bare name `model` and be served by another provider's deployment of it.
- During the grace period after a rotation, the old key was outside the budgets and limits of the key.

## 0.4.0: Responses API and image input

Full notes: [docs/releases/v0.4.0.md](docs/releases/v0.4.0.md).

### Added
- `POST /v1/responses`: the stateless part of OpenAI's Responses API, streamed and not, with functions, structured output and
  reasoning effort. Native on OpenAI, translated for the other providers. Relay keeps no conversation.
- PNG and JPEG images as input on both endpoints, for OpenAI, Anthropic, Gemini and Ollama. Inline only: Relay fetches no URL.
- Budgets reserve the most an image can cost; a priced model without a known limit takes no images.
- Chat Completions requests with tools reach OpenAI models whose tools exist only in the Responses API.
- Model settings for images, the Responses API and reasoning efforts; images and the endpoint in Playground, Compare, routing preview,
  request log and Analytics; four Failover Lab scenarios; four Prometheus metrics.
- Python client: `respond`, `stream_response` and helpers for images.
- `X-Relay-Upstream-Api` header. Settings `RELAY_MAX_IMAGE_BODY_BYTES`, `RELAY_IMAGE_MEMORY_BYTES`, `RELAY_MAX_IMAGE…`.

### Changed
- The gateway container may use 512 MB of memory, for image bodies.
- The Python engine gets neither feature and answers `501 engine_unsupported`.

### Fixed
- OpenAI's higher price for writing to its prompt cache is reserved and charged, on both engines. Earlier versions charged those tokens as ordinary input.
- After containers were replaced, the edge could answer 503 for up to 30 seconds longer than necessary.

### Migration
- `0004` keeps all data and leaves everything new off for existing models. See [upgrading](docs/upgrading.md#to-040).

## 0.3.0: provider ecosystem

Full notes: [docs/releases/v0.3.0.md](docs/releases/v0.3.0.md).

### Added
- Google Gemini, Groq, Mistral, DeepSeek, Together AI, OpenRouter, vLLM, LM Studio and any
  OpenAI-compatible endpoint. None of the hosted ones has been tested live.
- Several deployments of the same provider in a team, each with its own ID, key, limits and models.
- Guided setup with a free connection check, provider pages, diagnostics with what to do.
- Model discovery: import from the provider's list, review changes, nothing is applied by itself.
- Capabilities with their source; separate ones for streamed tools, parallel tools, strict schemas and
  embedding size.
- Prices with a start date, cached input, and the bases maximum and free.
- Compare mode in the Playground, deployment comparison in Analytics and a Grafana dashboard.
- Routing preview for requests with tools or a JSON schema; adding models to a policy by group.
- `RELAY_PROVIDER_LOCAL_HOSTS`, `RELAY_CUSTOM_ENDPOINTS`; `docker-compose.models.yml`, a simulated model server.
- `benchmarks/compare.py`: two versions under alternating load.

### Changed
- Adapters are per wire protocol; known providers are data in `presets.json`.
- Provider addresses are checked when the connection is made. Link-local addresses are always refused.
- Changing the host of a deployment removes its stored key.
- The Python client's distribution is named `relay-gateway-sdk`; the import stays `relay_sdk`.
- The routing decision of a request is stored once, which makes large policies faster.
- The Rust gateway limits metric labels to 500 provider and model names.

### Fixed
- Analytics charts could leave out requests of the last half second of an interval.
- The Python engine says which setting to change when it cannot call a provider.
- Failover Lab: its controls could be used while a reset was still running, which wiped the new fault.
- The Python client keeps provider fields of tool calls, which Gemini needs back.

### Migration
- `0003` keeps all data. See [upgrading](docs/upgrading.md#to-030), also for a host allowlist of your own.

## 0.2.0: modern AI workloads

Version numbers restart here at 0.2.0; the earlier `1.0.0` was never tagged or published.

### Added
- Tool calling, streamed and not, on OpenAI, Anthropic, Ollama and simulated providers.
- `response_format`: `json_object` and `json_schema`.
- `POST /v1/embeddings` and the `embeddings` key scope.
- Model capabilities (migration `0002`); routing and fallback only use models that can serve the
  request.
- Playground tools and output formats, capability editing on the Providers page, and tools and
  embeddings in the Python client.
- `RELAY_GATEWAY_MAX_IN_FLIGHT`: the gateway answers 503 `overloaded` beyond it.
- Gateway health on the overview, a sidebar that can be hidden, self-hosting on the landing page.
- `make doctor`, `make backup`, `make restore`, `make build`, `make restart`.
- Runbooks, service contracts, data privacy and configuration documentation.

### Changed
- Prometheus, Grafana, the collector and Jaeger are the Compose profile `observability`. `make up`
  and `make demo` keep them for new and existing installations.
- The request list and CSV export no longer read the columns they never returned.

### Fixed
- Accessibility: links in text are underlined, weight sliders are named, the routing preview's
  lists are valid; no sideways scrolling at 320 px.
- The reconciler no longer counts a request that its own settlement had already charged.

- A Claude answer that fails its schema is reported as `length`, not `stop`, and is not cached.
- Python engine: a NUL character in a prompt no longer loses the request record, and a provider
  credential that cannot be decrypted falls back instead of returning 500.
- `alembic downgrade 0001` works.

### Documentation
- [How Rust, Python, TypeScript and Lua are used](docs/technology-stack.md), with decision records
  for the dashboard and the Redis scripts.
- Load tests of tools, structured output, embeddings and fallback (`benchmarks/workloads.py`).

### Security
- Production mode refuses `RELAY_DEMO_MODE=true`.
- A warning at startup when open registration meets provider hosts on the local machine.

## 1.0.0 (never released)

Rust inference gateway, FastAPI control plane and Next.js dashboard.
