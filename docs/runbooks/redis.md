# Redis is down or full

Symptom: 503 `rate_limiter_unavailable`. PostgreSQL still holds keys, budgets and the ledger.

1. `docker compose ps redis`, `docker compose logs --tail 100 redis`.
2. Full: `docker compose exec redis redis-cli info memory`. It runs with `noeviction` on purpose;
   give it more memory in `docker-compose.yml`, or shorten the cache TTL or turn the cache off.
3. `docker compose up -d redis`. Limits and breakers start clean; nothing needs to be restored.

`RELAY_RATE_LIMIT_FAIL_MODE=open` serves without limits, shared breakers or concurrency caps while
Redis is down. Budgets still apply. Decide this before an incident, not during one.
