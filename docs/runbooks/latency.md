# Requests are slow

1. Open a slow request: the timeline shows whether time went to the provider, retries, fallback or
   the gateway itself.
2. Provider slow: lower the policy's attempt timeout, or choose the lowest-latency strategy.
3. Gateway slow (`relay_gateway_overhead_seconds`): check PostgreSQL and Redis load with
   `docker stats`, and lock waits on budgets:
   `select wait_event_type, count(*) from pg_stat_activity group by 1;`
   Every request of a team briefly locks its budget rows, which bounds throughput per budget.
