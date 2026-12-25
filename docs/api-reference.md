# API reference

Base URL `http://localhost:8000`. Every `/v1` call needs `Authorization: Bearer relay_sk_…`.
The interactive reference for all routes, including the dashboard API, is at `/docs`. `/v1` is served
by the Rust gateway; `/health/gateway` tells whether it is ready, `/health/ready` the same for the
dashboard API.

## POST /v1/chat/completions

A subset of OpenAI's Chat Completions API. **Any other field is refused** with 400
`unsupported_parameter`, so nothing is silently dropped. Tools, images, audio, JSON mode, `seed`,
`top_p` and `logprobs` are not supported.

| Field | Type | Notes |
| --- | --- | --- |
| `model` | string | Alias (`relay/auto`) or `provider/model` (`openai-sim/sim-gpt-small`) |
| `messages` | array | Roles `system`, `developer`, `user`, `assistant`; a string or text parts |
| `temperature` | 0 to 2 | Models that do not accept it are skipped |
| `max_tokens`, `max_completion_tokens` | integer | The same limit; default 1024. It bounds the budget reservation |
| `stop` | string or up to 4 | Models that do not accept it are skipped |
| `stream` | boolean | Server-sent events |
| `stream_options.include_usage` | boolean | A last chunk with usage |
| `n` | 1 | |
| `relay.strategy` | string | `priority`, `lowest_cost`, `lowest_latency`, `balanced`, `weighted_round_robin` |
| `relay.cache` | string | `default` (only temperature 0), `use`, `bypass`; the team must have the cache on |

From the OpenAI SDK, pass `relay` through `extra_body`.

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $RELAY_API_KEY" -H "Content-Type: application/json" \
  -d '{"model": "relay/auto", "messages": [{"role": "user", "content": "Say hello"}], "max_tokens": 50}'
```

The answer has the OpenAI shape plus a `relay` object:

```json
{
  "relay": {
    "request_id": "…", "provider": "openai-sim", "model": "sim-gpt-small", "simulated": true,
    "attempts": 2, "fallback_count": 1, "cache": "miss",
    "cost_usd": "0.000031", "cost_status": "metered", "latency_ms": 206.4, "ttft_ms": null
  }
}
```

### Streaming

Chunks as in the OpenAI API, ending in `data: [DONE]`. If the provider fails after text was sent,
the last event is `data: {"error": {"code": "stream_interrupted", …}}` and there is no `[DONE]`.

### Response headers

| Header | Meaning |
| --- | --- |
| `X-Relay-Request-Id` | Find the request in the log |
| `X-Relay-Provider`, `X-Relay-Model` | Who answered |
| `X-Relay-Fallback-Count` | Changes of provider |
| `X-Relay-Cache` | `hit`, `miss`, `bypass` or `off` |
| `X-Relay-Latency-Ms` | Total time; not on streams |
| `X-RateLimit-Limit`, `X-RateLimit-Remaining` | The request limit closest to its end |
| `Retry-After` | Seconds, when waiting helps |

## GET /v1/models

Aliases and models this key may use, in OpenAI's list format.

## Errors

```json
{"error": {"message": "…", "type": "…", "param": null, "code": "budget_exceeded", "request_id": "…"}}
```

| Status | Code | Meaning |
| --- | --- | --- |
| 400 | `invalid_request`, `invalid_json` | Malformed request |
| 400 | `unsupported_parameter` | A field Relay does not support |
| 400 | `no_compatible_model` | No model of the policy can serve this request |
| 400 | `provider_rejected_request` | The provider refused it as invalid |
| 400 | `content_policy_violation` | The provider refused the content |
| 401 | `invalid_api_key` | Missing, unknown, expired or revoked |
| 402 | `budget_exceeded` | The highest possible cost does not fit |
| 403 | `scope_missing`, `model_not_allowed` | The key may not do this |
| 404 | `model_not_found` | No such alias or model |
| 413 | `request_too_large` | Over `RELAY_MAX_BODY_BYTES` |
| 429 | `rate_limit_exceeded` | Wait for `Retry-After` |
| 429 | `request_exceeds_token_limit` | Larger than the whole bucket; waiting does not help |
| 500 | `internal_error` | A bug in Relay |
| 502 | `provider_error` | Every attempt failed |
| 503 | `no_eligible_provider`, `provider_rate_limited` | Nobody can answer now |
| 503 | `rate_limiter_unavailable` | Redis is down |
| 503 | `accounting_unavailable`, `auth_unavailable` | PostgreSQL is down |
| 504 | `provider_timeout`, `deadline_exceeded` | Too slow |

`error.details.attempts` lists what was tried.

## Operations

| Endpoint | Purpose |
| --- | --- |
| `GET /health/live` | The process runs |
| `GET /health/ready` | PostgreSQL and Redis answer; 503 otherwise |
| `GET /metrics` | Prometheus; needs `RELAY_METRICS_TOKEN` if one is set |

## Dashboard API

`/api/*` serves the web application with a session cookie, an `X-CSRF-Token` header and an Origin
check on every change. It is not a stable public interface. Permissions are in
[security.md](security.md).
