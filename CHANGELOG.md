# Changelog

## Unreleased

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
