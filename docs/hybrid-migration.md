# Hybrid migration: Rust gateway, Python control plane, TypeScript dashboard

Working checklist. Baseline: commit `648bba3`.

Historical: the migration shipped with 0.2.0 and this list is kept as its record. The Rust gateway is the default.
Set `RELAY_GATEWAY_ENGINE=python` in `.env` and run `make up` to go back.

- [x] Baseline suites recorded
- [x] Shared Lua scripts, one copy for both engines
- [x] Rust gateway: auth, configuration, limits, budgets, one non-streaming mock completion
- [x] Rust gateway: all providers, streaming, routing, caching, failures, recovery
- [x] Private endpoint: Playground, Lab, routing preview
- [x] Restricted PostgreSQL role
- [x] Edge proxy and `RELAY_GATEWAY_ENGINE` switch
- [x] Contract suite passes on both engines, and a direct comparison of the two
- [x] Two replicas: quotas, budgets, revocation, crash recovery
- [x] Outages: Python stopped, Redis down, PostgreSQL down
- [x] Upgrade with existing data, and switching back
- [x] Metrics, Grafana, traces through the deployed proxy
- [x] `make demo`, `make test`, `make test-e2e`
- [ ] CI on GitHub: the workflow has a gateway job, but it only runs on `master` and pull requests
- [x] Benchmarks of both engines
- [x] Documentation
