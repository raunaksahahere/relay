# Production readiness

State on 2026-12-28, version 0.2.0 (branch `v0.2.0`). **Relay has not run in production.** It has been
built and tested on one laptop with Docker Compose.

VERIFIED: exercised here, with a test or a recorded check. PARTIAL: some of it. UNVERIFIED: written
but not exercised. BLOCKED: needs something not available.

| Area | State | Evidence, or what is missing |
| --- | --- | --- |
| `/v1` on the Rust gateway: auth, routing, failover, streaming, limits, budgets | VERIFIED | backend suite against real PostgreSQL and Redis, with simulated providers |
| Tools, structured output, embeddings | PARTIAL | suite, vendor fixtures and load tests; not run against a hosted provider |
| Ollama | VERIFIED | `qwen3:4b`: chat, streaming, tools, JSON schema. Embeddings only against a fixture |
| OpenAI, Anthropic | BLOCKED | no keys; tested against wire-format fixtures only |
| Dashboard | VERIFIED | 17 browser tests in CI; axe (WCAG 2.2 AA rules) checks |
| Screen readers, browsers other than Chromium | UNVERIFIED | |
| Clean copy to running demo | VERIFIED | separate Compose project, with image layers cached on this machine |
| `/v1` with the Python API and worker stopped | VERIFIED | checked once on a running stack before 0.2.0 |
| Two gateway replicas behind the edge | VERIFIED | checked before 0.2.0; shared limits and budgets are covered by the suite |
| Upgrade from the previous version, restore, downgrade | VERIFIED | [rehearsal](releases/v0.2.0.md#upgrade-and-rollback-rehearsal) on an isolated stack |
| Tenant isolation, permissions | VERIFIED | tests walk every route; no external penetration test |
| Dependency advisories | VERIFIED | pip-audit, npm audit and cargo audit run in CI; `chrono` is flagged unmaintained |
| CI | VERIFIED | all jobs passed on the pull request |
| Performance | PARTIAL | one laptop, simulated providers ([performance](performance.md)) |
| Alerting | PARTIAL | rules exist; no Alertmanager, so nothing is delivered |
| TLS, public deployment, high availability of PostgreSQL and Redis | UNVERIFIED | not provided by this repository; Redis Cluster is not supported |
| Long-running soak, large data volumes | UNVERIFIED | query plans checked at 300,000 requests only |

## Ready for

Development, demonstration and self-hosted use by a small trusted team on one machine, with a local
model or with provider keys and low budgets while the two hosted adapters are new.

## Before serving strangers or money that matters

1. Verify the OpenAI and Anthropic adapters live.
2. Put TLS in front; set `RELAY_ENVIRONMENT=production`; disable registration.
3. Scheduled backups off the host, and a rehearsed restore.
4. Alert delivery.
5. A soak test at your own load.
