# Hybrid migration: Rust gateway, Python control plane, TypeScript dashboard

Working checklist. Baseline: commit `648bba3`.

In progress on the `hybrid-gateway` branch. The Python engine is still the default, and the
Docker stack does not run the Rust gateway yet.

- [x] Baseline suites recorded
- [x] Shared Lua scripts, one copy for both engines
- [x] Rust gateway: auth, configuration, limits, budgets, one non-streaming mock completion
- [x] Rust gateway: all providers, streaming, routing, caching, failures, recovery
- [x] Private endpoint: Playground, Lab, routing preview
- [ ] Restricted PostgreSQL role
- [ ] Edge proxy and `RELAY_GATEWAY_ENGINE` switch
- [ ] Contract suite passes on both engines, and a direct comparison of the two
- [ ] Two replicas: quotas, budgets, revocation, crash recovery
- [ ] Outages: Python stopped, Redis down, PostgreSQL down
- [ ] Upgrade with existing data, and switching back
- [ ] Metrics, Grafana, traces through the deployed proxy
- [ ] `make demo`, `make test`, `make test-e2e`, CI
- [ ] Benchmarks of both engines
- [ ] Documentation
