# PostgreSQL is down or out of connections

Without it every request is refused with 503: neither keys nor budgets can be checked.

1. `docker compose ps postgres`, its logs, and `df -h`.
2. Connections: `select usename, state, count(*) from pg_stat_activity group by 1, 2;`
   `relay_gateway` is the gateway. Each pool is bounded by `RELAY_GATEWAY_DB_POOL_SIZE` or
   `RELAY_DB_POOL_SIZE` per process; lower them or raise `max_connections` before adding replicas.
3. After recovery, holds whose settlement was lost are charged once by the worker.
