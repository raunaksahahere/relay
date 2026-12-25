# Changelog

## Unreleased

### Added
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

### Security
- Production mode refuses `RELAY_DEMO_MODE=true`.
- A warning at startup when open registration meets provider hosts on the local machine.

## 1.0.0

Rust inference gateway, FastAPI control plane and Next.js dashboard.
