# Production readiness

State on 2026-12-25, branch `product-hardening`. **Relay has not run in production.** It has been
built and tested on one laptop with Docker Compose.

VERIFIED: exercised here, with a test or a recorded check. PARTIAL: some of it. UNVERIFIED: written
but not exercised. BLOCKED: needs something not available.

| Area | State | Evidence, or what is missing |
| --- | --- | --- |
| `/v1` on the Rust gateway: auth, routing, failover, streaming, limits, budgets | VERIFIED | backend suite against real PostgreSQL and Redis, with simulated providers |
| Ollama | VERIFIED | `make test-live` with `qwen3:4b`, run before this pass |
| OpenAI, Anthropic | BLOCKED | no keys; tested against wire-format fixtures only |
| Dashboard | VERIFIED | 16 browser tests; axe (WCAG 2.2 AA rules) clean on 17 pages in both themes; 320 to 1920 px |
| Screen readers, browsers other than Chromium | UNVERIFIED | |
| Clean copy to running demo | VERIFIED | separate Compose project, with image layers cached on this machine |
| `/v1` with the Python API and worker stopped | VERIFIED | on that stack |
| Two gateway replicas behind the edge | VERIFIED | both served; shared limits and budgets are covered by the suite |
| Backup, restore, restart | VERIFIED | row counts and ledger total unchanged |
| Tenant isolation, permissions | VERIFIED | tests walk every route; no external penetration test |
| Dependency advisories | VERIFIED | pip-audit, npm audit: none; cargo audit: `chrono` unmaintained |
| CI on this branch | UNVERIFIED | not pushed; the new cargo audit step has never run |
| Performance | PARTIAL | one laptop, simulated providers ([performance](performance.md)) |
| Alerting | PARTIAL | rules exist; no Alertmanager, so nothing is delivered |
| TLS, public deployment, high availability of PostgreSQL and Redis | UNVERIFIED | not provided by this repository |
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
