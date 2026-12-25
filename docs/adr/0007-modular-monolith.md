# 7. A modular monolith

**Status:** accepted for the control plane; the gateway became a service of its own in [9](0009-rust-gateway.md)

**Context.** Limits, routing, budgets and logging take part in every request and share one
transaction in places.

**Decision.** One Python package with separate modules, run as two processes from one image: API and
worker. The dashboard is a separate Next.js application.

**Alternatives.** Services for auth, billing and routing would add network calls and partial failures
to the hot path and split the transaction that keeps money consistent.

**Consequences.** One deployment, one schema, plain function calls. Routing is a set of pure
functions and can be tested alone. Boundaries depend on discipline, not on the network.
