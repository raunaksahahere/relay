# 11. Lua scripts for shared state in Redis

**Status:** accepted; written after the decision, to record what the code does. Extends
[3](0003-token-bucket.md) and [4](0004-distributed-circuit-breakers.md)

**Context.** Gateway replicas and Python workers decide against the same quotas, circuits and
concurrency caps. Reading and then writing in two commands lets two of them take the same
remainder.

**Decision.** Each decision is one Lua script, run by Redis without interruption and using Redis
time. The files in `apps/api/app/lua` are loaded by Python and compiled into the Rust gateway.
Operations that need no decision stay plain commands.

**Alternatives.** `WATCH` with `MULTI` retries under the very contention it is meant to handle.
Locks add round trips and a lease to get wrong. Limits in PostgreSQL add row contention to every
request.

**Consequences.** One round trip per decision, and both engines behave the same.

**Trade-offs and limits.** A script blocks Redis while it runs and is not rolled back if it fails
partway. State is as durable as Redis is configured to be, so money stays in PostgreSQL
([5](0005-reservation-budgets.md)). `limit_acquire` spans keys without a common hash tag, so
Redis Cluster is not supported. Details: [technology stack](../technology-stack.md#lua-atomic-redis-operations).
