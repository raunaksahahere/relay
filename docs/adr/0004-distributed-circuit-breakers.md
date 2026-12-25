# 4. Circuit breakers shared through Redis

**Status:** accepted

**Context.** With a breaker per process, each worker has to discover an outage for itself, and
after recovery each sends its own probes.

**Decision.** One state machine per provider in Redis, changed only by Lua scripts. Permits carry a
generation, and results of an older generation are ignored. Probes are leased and expire.

**Alternatives.** Breakers in memory: no round trip, but slower to react and different per worker.

**Consequences.** One worker's findings protect all. A crashed worker cannot block recovery. Late
failures cannot reopen a circuit. The cost is one Redis call before and after each attempt.
Provider rate limits do not count as failures: the provider is up.
