# Deployment

Relay has been run and tested with Docker Compose on one machine. It has not been deployed to a
public cloud; the production notes below follow from the design.

## Compose

```bash
make up      # creates .env with random secrets, builds, starts, waits until healthy
make demo    # the same plus demo data and one-click sign-in; not for the internet
```

Ports bind to 127.0.0.1: web 3000, API 8000, Grafana 3001, Prometheus 9090, Jaeger 16686. Change
them with `WEB_PORT`, `API_PORT`, `GRAFANA_PORT`, `PROMETHEUS_PORT` and `JAEGER_PORT` in `.env`.
Migrations run in their own container before the services start, and also create the gateway's
database role. Port 8000 is the edge proxy: `/v1` goes to the gateway, the rest to the dashboard
API. No Rust toolchain is needed. The first build takes about five minutes.

## Production checklist

1. Put a TLS proxy in front of `web` (dashboard) and `edge` (`/v1` only). Turn off response buffering,
   or streaming will arrive in one piece. Never expose port 8081 of the gateway. Do not let any
   proxy retry a POST: it could be billed twice.
2. Set `RELAY_ENVIRONMENT=production`, `RELAY_COOKIE_SECURE=true`, `RELAY_METRICS_TOKEN`,
   `RELAY_WEB_ORIGIN` and `RELAY_PUBLIC_API_URL`. In production, Relay
   refuses to start without secure cookies and a metrics token.
3. Set `RELAY_DEMO_MODE=false`, `RELAY_MOCK_PROVIDERS_ENABLED=false` and, for a private
   installation, `RELAY_REGISTRATION_ENABLED=false` once your account exists.
4. Use managed PostgreSQL with backups. Give Redis `maxmemory-policy noeviction`: evicting a quota
   or breaker key would silently change behaviour.
5. Keep `RELAY_SECRET_KEY` and `RELAY_ENCRYPTION_KEYS` in a secret store and back them up. Losing
   the first invalidates every API key; losing the second, every provider credential.
   `RELAY_SESSION_SECRET`, `RELAY_INTERNAL_KEY` and `RELAY_GATEWAY_DB_PASSWORD` can be replaced:
   the first signs everyone out, the others need a restart with `make up`.
6. Point Prometheus at every gateway (port 8081), API and worker container, with the metrics token, and give alerts a receiver.
   Set a Grafana password and turn off anonymous access if Grafana leaves localhost.

## Scaling

- **Gateway**: stateless. Add replicas; each holds at most `RELAY_GATEWAY_DB_POOL_SIZE` connections.
- **Dashboard API**: stateless. Add workers (`--workers`) and containers. Connections to PostgreSQL are at
  most `workers × (pool size + overflow)`, 20 per worker by default; use PgBouncer in session mode
  or lower the pool when there are many.
- **Worker**: one is enough; more give failover. Jobs elect a leader through advisory locks.
- **Shutdown**: on SIGTERM the gateway and the API finish running requests for up to 25 seconds.
  Give the containers at least 30.

## Upgrades and rotation

- **Back up before you update the checkout**, because the new Compose file refuses every command until
  `make setup` has added its settings to `.env`: `docker compose exec -T postgres pg_dump -U relay -Fc relay > relay.dump`, and
  keep `.env` with it. A dump without the keys in `.env` cannot be used. Redis needs no backup.
- `make up` upgrades: it adds new secrets to `.env` without changing existing ones, migrates, and
  replaces the containers. After editing `infrastructure/edge`, also run
  `docker compose restart edge`. Without Compose, run `alembic upgrade head`, then
  `python -m app.gateway_role`, before new containers start.
- Rotate the encryption key by putting a new Fernet key first in the comma-separated list. New
  values use the first key; old ones still decrypt. Drop the old key after each provider
  credential has been saved again.
- Rotate API keys in the dashboard, with a grace period in which both work.

## Configuration changes

Providers, policies, limits, budgets and keys are read from PostgreSQL with each request's
authentication, so a change or a revocation applies to the next request on every replica. Nothing
restarts. Environment variables need `make up`.

## Switching engines

`RELAY_GATEWAY_ENGINE` in `.env` decides who runs `/v1`, the Playground and the Lab, together:

```bash
RELAY_GATEWAY_ENGINE=python    # in .env, to roll back; rust to return
make up
```

Both engines use the same tables, keys, quotas and cache, so nothing is converted and nobody is
signed out. Containers are replaced, so expect a few seconds in which requests are refused; clients
should retry on 503. A request that failed in one engine is never repeated in the other.

**What the Python engine can do.** Chat, streaming, tools, structured output and embeddings, with the same limits,
budgets, retries, fallback, cache and records, for deployments of these presets with default compatibility settings:
OpenAI, Anthropic, Ollama, simulated. It cannot call Gemini, Groq, Mistral, DeepSeek, Together AI, OpenRouter,
vLLM, LM Studio or OpenAI-compatible endpoints, and does not limit the number of names in its metrics.

What a team with such deployments sees after switching:

| Request for | Result |
| --- | --- |
| A model of one of them, by name | 503 `no_eligible_provider`. The message names the setting, and there is no `Retry-After` |
| A policy with only such models | The same |
| A policy that also has other models | Answered by the next model **of that policy**. The request log shows the others as `engine_unsupported` |

A request never goes to a model outside the policy it names. The third case can still surprise: all traffic
of a policy moves to what was its fallback, with that model's price and data location. Before switching, look for
affected deployments under **Providers**; afterwards each shows a warning. Configuration is kept, and works
again on return to `rust`.

To go back to a release from before the gateway, check it out and start it with the same `.env`.
The schema has not changed since then. The extra database role does no harm. Sessions and
invitations created after the upgrade stop working, because that release does not know
`RELAY_SESSION_SECRET`.

### Removing the Python engine

It is kept in 0.4.0 without new features ([decision](adr/0013-python-engine-in-0-4-0.md)). It can go when all of these hold: the Rust gateway has run for 30 days as
the default without a rollback; OpenAI and Anthropic have been verified live through it; the ledger
and the budget counters agreed at the end of that time. Then delete `api/gateway.py`,
`services/gateway.py`, `services/run.py`, the switch, and the tests marked `only_python`.

## Settings

All are environment variables. Compose passes the ones in `.env.example`. Add others under
`x-api.environment`, and under `gateway.environment` if they concern requests: body and token
limits, global limits, retries, stream and deadline times, the provider host settings and tracing. **Set
those to the same value in both.**

| Variable | Default | Meaning |
| --- | --- | --- |
| `RELAY_DATABASE_URL`, `RELAY_REDIS_URL` | required | `postgresql+asyncpg://…`, `redis://…` |
| `RELAY_SECRET_KEY` | required | Keys the digests of API keys; 32 characters or more |
| `RELAY_SESSION_SECRET` | `RELAY_SECRET_KEY` | Keys the digests of sessions and invitations. API and worker only |
| `RELAY_INTERNAL_KEY` | required | Signs calls from the dashboard API to the gateway; 32 characters or more, unlike the others |
| `RELAY_GATEWAY_ENGINE` | `rust` | `rust` or `python`; for the edge proxy and the API |
| `RELAY_GATEWAY_INTERNAL_URL` | set by Compose | Where the API finds the gateway's private port |
| `RELAY_GATEWAY_DB_PASSWORD` | required | Password of the role `relay_gateway` |
| `RELAY_GATEWAY_DB_POOL_SIZE` | 20 | Connections per gateway |
| `RELAY_GATEWAY_LISTEN`, `RELAY_GATEWAY_INTERNAL_LISTEN` | ports 8080, 8081 | Public and private address of the gateway |
| `RELAY_GATEWAY_DRAIN_SECONDS` | 25 | How long the gateway finishes requests on shutdown |
| `RELAY_ENCRYPTION_KEYS` | required | Fernet keys, comma-separated, newest first |
| `RELAY_ENVIRONMENT` | `development` | `development`, `test` or `production` |
| `RELAY_LOG_LEVEL` | `INFO` | |
| `RELAY_DB_POOL_SIZE`, `RELAY_DB_MAX_OVERFLOW` | 10, 10 | Connections per worker process |
| `RELAY_WEB_ORIGIN` | `http://localhost:3000` | Origin allowed to change data |
| `RELAY_PUBLIC_API_URL` | `http://localhost:8000` | Base URL shown in code samples |
| `RELAY_CORS_ORIGINS` | empty | Further browser origins, comma-separated |
| `RELAY_SESSION_TTL_HOURS`, `RELAY_SESSION_IDLE_HOURS` | 168, 24 | Session lifetime |
| `RELAY_COOKIE_SECURE` | `false` | Must be `true` behind HTTPS |
| `RELAY_TRUST_FORWARDED_FOR` | `false` | Use `X-Forwarded-For`; only behind a proxy that sets it |
| `RELAY_REGISTRATION_ENABLED` | `true` | Whether strangers can sign up |
| `RELAY_LOGIN_ATTEMPTS_PER_15M` | 10 | Per account and per address |
| `RELAY_MAX_BODY_BYTES` | 1000000 | Request size limit; with images `RELAY_MAX_IMAGE_BODY_BYTES`, 20000000 |
| `RELAY_DEFAULT_MAX_OUTPUT_TOKENS`, `RELAY_MAX_OUTPUT_TOKENS` | 1024, 16384 | Used if a request sets none; upper bound |
| `RELAY_GLOBAL_RPM`, `RELAY_GLOBAL_TPM` | 0 | Limit for the whole installation; 0 is off |
| `RELAY_RATE_LIMIT_FAIL_MODE` | `closed` | `open` serves without limits while Redis is down |
| `RELAY_RETRY_BASE_MS`, `RELAY_RETRY_CAP_MS` | 100, 2000 | Backoff |
| `RELAY_RETRY_AFTER_MAX_MS` | 2000 | Longest provider wait Relay sits out before falling back |
| `RELAY_RETRY_BUDGET_RATIO`, `RELAY_RETRY_BUDGET_BURST` | 0.2, 20 | Retries per team in ten seconds |
| `RELAY_STREAM_IDLE_TIMEOUT_MS` | 30000 | Longest gap between stream events |
| `RELAY_MAX_DEADLINE_MS` | 300000 | Upper bound for any request |
| `RELAY_RESERVATION_GRACE_SECONDS` | 60 | Added before an open reservation counts as orphaned |
| `RELAY_HEALTH_INTERVAL_SECONDS`, `RELAY_HEALTH_STALE_SECONDS` | 30, 120 | Provider health checks |
| `RELAY_STATS_STALE_SECONDS` | 600 | Age at which routing signals are ignored |
| `RELAY_ALERT_INTERVAL_SECONDS` | 15 | Alert evaluation |
| `RELAY_PROVIDER_HOST_ALLOWLIST` | known providers, localhost, Ollama hosts | Hosts a provider URL may use |
| `RELAY_PROVIDER_LOCAL_HOSTS`, `RELAY_CUSTOM_ENDPOINTS` | empty, `allowlist` | [Custom endpoints](guides/custom-endpoints.md) |
| `RELAY_TOOL_SERVERS`, `RELAY_DOCUMENTS_ENABLED` | `[]`, `false` | [Tools and documents](guides/tools.md) |
| `RELAY_OLLAMA_BASE_URL` | `http://localhost:11434` | Default for new teams |
| `RELAY_MOCK_PROVIDERS_ENABLED`, `RELAY_LAB_ENABLED` | `true` | Simulated providers, Failover Lab |
| `RELAY_DEMO_MODE` | `false` | One-click demo sign-in |
| `RELAY_OTEL_ENDPOINT`, `RELAY_OTEL_SAMPLE_RATIO` | empty, 1.0 | OTLP gRPC endpoint; empty is off |
| `RELAY_METRICS_TOKEN` | empty | Bearer token for `/metrics` |
| `RELAY_CATALOG_PATH` | bundled `catalog.json` | Providers, models and prices given to new teams |
| `RELAY_TRACE_UI_URL`, `RELAY_GITHUB_URL` | empty | Links in the dashboard |

The web container reads `API_INTERNAL_URL` at run time.
