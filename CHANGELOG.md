# Changelog

## Unreleased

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
