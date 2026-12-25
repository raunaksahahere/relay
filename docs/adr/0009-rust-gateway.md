# 9. A Rust gateway beside the Python control plane

**Status:** accepted; replaces the gateway part of [1](0001-fastapi.md) and
[7](0007-modular-monolith.md)

**Context.** Every inference request pays for the gateway in CPU, memory and tail latency, and an
incident or release of the dashboard API should not stop inference. Accounts, configuration and
analytics have neither problem.

**Decision.** `/v1`, the Playground and the Failover Lab run in one Rust service. FastAPI keeps
sessions, teams, configuration, analytics and background jobs, and is the only owner of the schema.
Both use the same PostgreSQL and Redis, and load the same Lua scripts. The dashboard API reaches
the gateway over a private port with short-lived signed tokens. An edge proxy gives both one
address.

**Alternatives.** A Rust proxy in front of the Python pipeline would keep both costs. Rewriting the
control plane too would add risk without a benefit for requests.

**Consequences.** Inference continues while Python is stopped, and the gateway runs with a
restricted database role. The price is two languages and, for one rollback window, two
implementations of the pipeline, which one test suite holds together. When the Python engine may go
is written in [deployment](../deployment.md#removing-the-python-engine).
