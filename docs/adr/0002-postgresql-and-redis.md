# 2. PostgreSQL for truth, Redis for coordination

**Status:** accepted

**Context.** Money must survive any crash. Rate limits and breaker state are read on every
request and are worthless after a minute.

**Decision.** Accounts, configuration, budgets and the ledger live in PostgreSQL. Buckets, breaker
state, slots, signals and the cache live in Redis.

**Alternatives.** Only PostgreSQL: simpler, but limits would add row contention to every request.
Budgets in Redis: faster, but a lost write would lose money data.

**Consequences.** Losing Redis loses no money data. A Redis outage stops traffic by default,
because running without limits is the worse surprise; an operator can choose otherwise. This
covers requests that have a limit to check: see
[when Redis fails](../technology-stack.md#when-redis-fails). Each
request costs a few PostgreSQL transactions, which is the largest part of the overhead.
