# 3. Token buckets for rate limits

**Status:** accepted

**Context.** Limits apply to requests and to tokens, for a team and for each key, across workers.

**Decision.** Token buckets in one Lua script. It checks all buckets and debits all or none, using
the time of the Redis server.

**Alternatives.** Fixed windows allow twice the limit around a boundary. Sliding logs are exact
but store every request. GCRA is equivalent, but its state is harder to explain in a dashboard.

**Consequences.** Bursts are explicit, state is two numbers per bucket, and `Retry-After` is
computed. Token use is only known afterwards, so estimates are debited first and corrected later.
Scripts with several keys tie a team to one Redis node.
