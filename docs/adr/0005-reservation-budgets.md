# 5. Reserve the maximum cost before each call

**Status:** accepted

**Context.** The cost is known after the call. Checking "spent < limit" first lets any number of
parallel requests through together.

**Decision.** Before each attempt, one conditional UPDATE adds the highest possible cost to
`reserved` if spent, reserved and this amount fit the limit. Afterwards the ledger entry is posted
and the reservation settled in one transaction.

**Alternatives.** Alerts after the fact do not enforce anything. Counters in Redis are faster but
would have to be reconciled with the ledger after failures.

**Consequences.** Parallel requests cannot overspend. Requests may be refused although their real
cost would have fitted, so clients should set `max_tokens`. The budget row is a point of
contention, which limits throughput per budget. Crashed requests are charged in full.
