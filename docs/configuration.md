# Configuration

`make setup` writes `.env` with new secrets; [`.env.example`](../.env.example) lists what you are
likely to change. All names below start with `RELAY_`. Providers, models, routing, limits, budgets
and keys are not environment settings: you set them in the dashboard and they apply to the next
request.

A variable only reaches a container if `docker-compose.yml` passes it on. To set one that is not
listed there, add it to the service's `environment`, for the gateway and the API both where the
table says so, then run `make up`.

## Secrets

| Setting | Used by | Notes |
| --- | --- | --- |
| `SECRET_KEY` | API, gateway, worker | Keys the API-key digests. Changing it invalidates every API key |
| `SESSION_SECRET` | API | Sessions, CSRF, invitations |
| `ENCRYPTION_KEYS` | API, gateway, worker | Fernet keys, comma-separated; the first encrypts, all decrypt |
| `INTERNAL_KEY` | API, gateway | Signs the dashboard's calls to the gateway |
| `GATEWAY_DB_PASSWORD` | migration job, gateway | The gateway's restricted database role |
| `METRICS_TOKEN` | API, gateway | Bearer token for `/metrics`; required in production |

`POSTGRES_PASSWORD`, `GRAFANA_ADMIN_PASSWORD` (no prefix) are used by Compose.

## Access

| Setting | Default | |
| --- | --- | --- |
| `ENVIRONMENT` | `development` | `production` refuses insecure settings |
| `DEMO_MODE` | `false` | One-click sign-in for anyone who can reach the site |
| `REGISTRATION_ENABLED` | `true` | `false` for a private installation |
| `COOKIE_SECURE` | `false` | `true` behind HTTPS |
| `WEB_ORIGIN`, `PUBLIC_API_URL` | localhost | The addresses people and clients use |
| `CORS_ORIGINS` | empty | Extra browser origins |
| `PROVIDER_HOST_ALLOWLIST` | the known providers and local hosts | Hosts a provider URL may use over HTTPS. `*` stands for one part of a name: `*.openai.azure.com` |
| `PROVIDER_LOCAL_HOSTS` | empty | Your own model servers, `host` or `host:port`. HTTP and no key are allowed |
| `CUSTOM_ENDPOINTS` | `allowlist` | `public` also allows any public HTTPS endpoint |
| `LOGIN_ATTEMPTS_PER_15M` | 10 | Per address and per email |

The three provider settings are explained in [custom endpoints](guides/custom-endpoints.md) and have to be the same for the
API, the worker and the gateway; Compose takes care of that.

## Requests (gateway)

| Setting | Default | |
| --- | --- | --- |
| `GATEWAY_MAX_IN_FLIGHT` | 1024 | Requests and open streams; beyond it 503 |
| `GATEWAY_DRAIN_SECONDS` | 25 | Time given to open requests at shutdown |
| `MAX_BODY_BYTES` | 1000000 | Text requests |
| `MAX_IMAGE_BODY_BYTES` | 20000000 | Requests with images; at most 32000000, the limit of the edge. Also for the API, which passes on the Playground's requests |
| `IMAGE_MEMORY_BYTES` | 64000000 | Bodies over `MAX_BODY_BYTES` held at once by one gateway; beyond it 503 `overloaded` |
| `MAX_IMAGES`, `MAX_IMAGE_BYTES` | 10, 5000000 | Per request; per image |
| `MAX_IMAGE_TOTAL_BYTES` | 14000000 | All images of a request, decoded. Not passed on by Compose |
| `MAX_IMAGE_SIDE`, `MAX_IMAGE_PIXELS`, `MAX_IMAGE_TOTAL_PIXELS` | 8000, 25000000, 50000000 | Not passed on by Compose |
| `DEFAULT_MAX_OUTPUT_TOKENS`, `MAX_OUTPUT_TOKENS` | 1024, 16384 | |
| `MAX_DEADLINE_MS`, `STREAM_IDLE_TIMEOUT_MS` | 300000, 30000 | |
| `RETRY_BASE_MS`, `RETRY_CAP_MS`, `RETRY_AFTER_MAX_MS` | 100, 2000, 2000 | |
| `RETRY_BUDGET_RATIO`, `RETRY_BUDGET_BURST` | 0.2, 20 | Bounds retries across requests |
| `GLOBAL_RPM`, `GLOBAL_TPM` | 0 (off) | Across all teams |
| `RATE_LIMIT_FAIL_MODE` | `closed` | `open` serves without limits while Redis is down |
| `RESERVATION_GRACE_SECONDS` | 60 | Before the worker settles an abandoned hold |

## Features and observability

| Setting | Default | |
| --- | --- | --- |
| `MOCK_PROVIDERS_ENABLED`, `LAB_ENABLED` | `true` | Simulated providers and the Failover Lab |
| `SEMANTIC_CACHE` | `true` | `false` stops the [semantic cache](guides/semantic-cache.md) for every team. `true` turns it on for none |
| `SEMANTIC_CACHE_MAX_BYTES` | 33554432 | What it may store for all teams together. When it is full, nothing new is stored |
| `OTEL_ENDPOINT`, `OTEL_SAMPLE_RATIO` | collector, 1.0 | Empty endpoint: no export |
| `TRACE_UI_URL` | Jaeger | Link from a request to its trace |
| `LOG_LEVEL` | `INFO` | |
| `COMPOSE_PROFILES` (no prefix) | `observability` | Empty leaves out Prometheus, Grafana, collector, Jaeger |

Log retention, content logging and the response cache are team settings in the dashboard.
