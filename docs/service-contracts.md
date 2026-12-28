# Service contracts

```mermaid
flowchart LR
  client[API client] -->|/v1, API key| edge[Edge proxy]
  browser[Browser] --> web[Next.js]
  web -->|/api, session cookie| api[Dashboard API, Python]
  edge -->|/v1| gateway[Inference gateway, Rust]
  edge -->|everything else| api
  api -->|/internal/v1, signed token| gateway
  gateway --> providers[Providers]
  gateway --> pg[(PostgreSQL)]
  api --> pg
  worker[Worker, Python] --> pg
  gateway --> redis[(Redis)]
  api --> redis
  worker --> redis
```

Which side owns which table and Redis key is in [architecture](architecture.md#who-owns-what); what
each language does is in [technology stack](technology-stack.md).

## The contracts, and what holds them

| Contract | Source of truth | Checked by |
| --- | --- | --- |
| Public `/v1` behaviour | the backend test suite | the same tests run against both engines |
| Database schema | Alembic in `apps/api` | the suite runs the gateway on the migrated schema, as its restricted role |
| Gateway privileges | `apps/api/app/gateway_role.py` | a test that the role cannot do more |
| Redis keys and atomic operations | `apps/api/app/lua`, embedded by both | limit, breaker and budget tests on both engines |
| Encrypted credentials, key digests | Fernet and HMAC, same environment keys | requests with keys issued by Python, served by Rust |
| Private endpoint | below | tests with wrong, expired and altered tokens |
| OpenAI's Responses API, both as Relay serves it and as it calls it | OpenAI's API reference and the types of its Python client, read on 2026-12-28 | `tests/contract/test_responses_upstreams.py`, `tests/integration/test_responses.py`; the official clients in `examples/` |
| Dashboard JSON | the FastAPI handlers | `apps/web/types/api.ts` is written by hand; browser tests cover it |

## Private endpoint

The dashboard API calls `POST /internal/v1/chat` and `/internal/v1/responses` (Playground, Lab) and
`POST /internal/v1/routing/preview` on port 8081, which Compose does not publish. Each call carries
an HS256 token signed with `RELAY_INTERNAL_KEY`:

| Claim | Meaning |
| --- | --- |
| `iss`, `aud` | `relay-api`, `relay-gateway` |
| `exp` | 30 seconds after issue |
| `sub`, `team` | The signed-in user and the team, after the API checked permission |
| `op` | `playground`, `lab` or `preview` |
| `body` | SHA-256 of the exact body |

No header from the browser is passed on.

## Changing a contract

Change both engines and add the test to the shared suite in the same commit. Migrations only add
while the Python engine remains the rollback path.

## Limitation

The dashboard's TypeScript types are not generated from the OpenAPI document, because most handlers
return untyped dictionaries. A renamed field is caught only where a test or a page uses it.
