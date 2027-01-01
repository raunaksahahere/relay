# API reference

Base URL `http://localhost:8000`. Every `/v1` call needs `Authorization: Bearer relay_sk_…`.
The interactive reference for all routes, including the dashboard API, is at `/docs`. `/v1` is served
by the Rust gateway; `/health/gateway` tells whether it is ready, `/health/ready` the same for the
dashboard API.

## POST /v1/chat/completions

A subset of OpenAI's Chat Completions API. **Any other field is refused** with 400
`unsupported_parameter`, so nothing is silently dropped. Audio, files, `seed`, `top_p` and
`logprobs` are not supported.

| Field | Type | Notes |
| --- | --- | --- |
| `model` | string | Alias (`relay/auto`) or `<deployment ID>/<model>` (`openai-sim/sim-gpt-small`, `groq/openai/gpt-oss-20b`) |
| `messages` | array | Roles `system`, `developer`, `user`, `assistant`, `tool`; a string or text parts. User messages also take `image_url` parts, see [images](guides/images.md) |
| `tools` | up to 128 functions | See [tool calling](#tool-calling) |
| `tool_choice` | `none`, `auto`, `required` or a named function | Needs `tools` |
| `parallel_tool_calls` | boolean | `false` asks for at most one call. Needs `tools` |
| `response_format` | `text`, `json_object`, `json_schema` | See [structured output](#structured-output) |
| `temperature` | 0 to 2 | Models that do not accept it are skipped |
| `max_tokens`, `max_completion_tokens` | integer | The same limit; default 1024. It bounds the budget reservation |
| `stop` | string or up to 4 | Models that do not accept it are skipped |
| `stream` | boolean | Server-sent events |
| `stream_options.include_usage` | boolean | A last chunk with usage |
| `n` | 1 | |
| `relay.strategy` | string | `priority`, `lowest_cost`, `lowest_latency`, `balanced`, `weighted_round_robin` |
| `relay.cache` | string | `default` (only temperature 0), `use`, `bypass`; the team must have the cache on |
| `relay.semantic_cache` | boolean | Chat Completions only. `true` allows the [answer to a similar question](guides/semantic-cache.md), if the team allows it for the alias. Default `false` |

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

### Tool calling

`tools`, `tool_calls` and `tool` messages have OpenAI's shapes. Relay returns the calls the model
asks for; it never runs them. The answer has `finish_reason: "tool_calls"` and, if there is no
text, `content: null`. Append that message **unchanged** and one `tool` message per call, then ask
again. (Gemini's calls carry an `extra_content` field that has to come back.) Every
call needs its result before the conversation continues.

When streaming, `delta.tool_calls` carries pieces by `index`: the first piece of a call has its
`id` and `name`, the rest only `arguments`. A call counts as content: after its first piece Relay
no longer switches providers. Arguments are text written by a model, so parse and check them.

### Structured output

`{"type": "json_object"}` asks for any JSON object.
`{"type": "json_schema", "json_schema": {"name": "…", "schema": {…}}}` asks for one matching a
schema. Relay passes the request to the provider and **does not check the answer**. An answer cut
off by `max_tokens` has `finish_reason: "length"` and may not parse. On the Responses endpoint a complete answer that is not JSON at all
is reported as `invalid_structured_output` instead; it is still charged.

### Which models can serve a request

A request only reaches models marked as able to serve it, including on fallback. If none is, the
answer is 400 `no_compatible_model` with the reason per candidate. See
[providers](providers.md#capabilities).

Some models can serve a schema only without `stream` or `tools`, see
[combinations](provider-capabilities.md#combinations). Such a request is refused or goes to another model, and no field
is dropped.

### Streaming

Chunks as in the OpenAI API, ending in `data: [DONE]`. If the provider fails after text was sent,
the last event is `data: {"error": {"code": "stream_interrupted", …}}` and there is no `[DONE]`.

### Response headers

| Header | Meaning |
| --- | --- |
| `X-Relay-Request-Id` | Find the request in the log |
| `X-Relay-Provider`, `X-Relay-Model` | Who answered |
| `X-Relay-Upstream-Api` | `chat` or `responses`: which API of the provider was called |
| `X-Relay-Fallback-Count` | Changes of provider |
| `X-Relay-Cache` | `hit`, `miss`, `bypass` or `off` |
| `X-Relay-Semantic-Cache` | `hit`, `would_hit`, `miss`, `abstain`, `bypass` or `skipped`; only if the request asked for it |
| `X-Relay-Latency-Ms` | Total time; not on streams |
| `X-RateLimit-Limit`, `X-RateLimit-Remaining` | The request limit closest to its end |
| `Retry-After` | Seconds, when waiting helps |

### Request headers

| Header | |
| --- | --- |
| `X-Relay-Session-Id` | Groups requests, for example of one conversation. Up to 80 letters, digits and `. _ : -` |
| `X-Relay-Project` | The same for spending by project, up to 60 |
| `X-Relay-End-User` | Who the request is for, up to 256 characters. Stored as a keyed digest only |

On every `/v1` endpoint of the Rust gateway; the Python engine ignores them. They [group requests](guides/sessions.md) of the key's own
team and never choose a team. A key [tied to a project or an end user](guides/keys-and-ceilings.md) accepts no other. `x-claude-code-session-id` is used when the first is missing.

### Prompt templates

`relay.prompt` in a request to Chat Completions, Responses or Messages names a [template](guides/prompts.md) of the key's team:

```json
{"model": "relay/auto", "relay": {"prompt": {"name": "support", "label": "production", "variables": {"question": "Why?"}}}}
```

| Field | |
| --- | --- |
| `name` | The template. Unknown or archived: `404 prompt_not_found` |
| `version` or `label` | One of them. Without either, the label `production` |
| `variables` | Values by name. Missing, unknown or of the wrong type: `400 prompt_variables_invalid`, which never repeats the value |

Its messages come before those of the request, which may then have none. In Responses and Messages requests its system messages become
`instructions` or `system`, and a request that has its own is refused. The header `x-relay-prompt: support@3` and `relay.prompt` in Chat
Completions answers say what was used.

`GET /api/client/prompts/{name}?version=` or `?label=` returns the text to a key with the scope `prompts`.

## POST /v1/responses

The stateless part of OpenAI's Responses API. **Any other field or value is refused.** `null` means "not set".
How it behaves: [the Responses API](guides/responses-api.md).

| Field | Accepted |
| --- | --- |
| `model` | As for chat |
| `input` | A string, or items: `message` (`input_text`, `input_image`; in assistant messages `output_text`, `refusal`), `function_call`, `function_call_output` with text, `reasoning` as Relay returned it |
| `instructions` | string |
| `max_output_tokens` | integer from 16; default 1024 |
| `stream` | boolean |
| `temperature` | 0 to 2. With reasoning models only if `reasoning.effort` is `none` |
| `tools` | up to 128 of type `function`. No built-in tools such as web search |
| `tool_choice` | `none`, `auto`, `required` or `{"type": "function", "name": …}` |
| `parallel_tool_calls` | boolean |
| `text.format` | `text`, `json_object`, `json_schema` |
| `reasoning.effort` | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`; only models that list the value |
| `store`, `background` | `false` |
| `truncation` | `disabled` |
| `include` | `reasoning.encrypted_content`, which is always returned |
| `prompt_cache_key`, `client_metadata` | Accepted because Codex always sends them. Not stored and not passed to the provider |
| `relay.strategy` | As for chat |

Not supported, among others ([full list](guides/responses-api.md#what-is-supported)): `previous_response_id`, `conversation`, `prompt`, `metadata`, `top_p`, `reasoning.summary`,
`text.verbosity`, files, audio, and reading, listing or cancelling stored responses.

The answer is a `response` object without a `relay` field; the [headers](#response-headers) say who answered. Answers are not cached.

## POST /v1/messages

A documented part of Anthropic's Messages API, for Anthropic's libraries and Claude Code. Rust gateway only. Needs the header
`anthropic-version`; the key may come in `x-api-key`. Fields, translation, streaming, cost and errors:
[the Messages API](guides/messages-api.md).

`POST /v1/messages/count_tokens` returns `{"input_tokens": n}`: the provider's count, or an estimate that is marked as one.

## POST /v1/embeddings

Needs a key with the `embeddings` scope.

| Field | Type | Notes |
| --- | --- | --- |
| `model` | string | `provider/model` of an embedding model, or an alias that lists one |
| `input` | string or 1 to 2048 strings | Not token arrays |
| `encoding_format` | `float`, `base64` | The official SDKs ask for `base64` and decode it |
| `dimensions` | integer | Passed to the provider |
| `relay.strategy` | string | As for chat |

The answer has OpenAI's shape plus `relay`. Only input tokens are billed. Budgets, rate limits,
retries and the request log work as for chat; answers are not cached.

**An alias never changes the embedding model.** Vectors of different models cannot be compared, so
fallback moves only to another provider of the same upstream model, taken from the first embedding
model in the policy. If none can answer, the request fails.

```bash
curl http://localhost:8000/v1/embeddings \
  -H "Authorization: Bearer $RELAY_API_KEY" -H "Content-Type: application/json" \
  -d '{"model": "openai-sim/sim-embed", "input": ["first", "second"]}'
```

## GET /v1/models

Aliases and models this key may use, in OpenAI's list format, or in Anthropic's when the request has an `anthropic-version` header.

## Errors

```json
{"error": {"message": "…", "type": "…", "param": null, "code": "budget_exceeded", "request_id": "…"}}
```

| Status | Code | Meaning |
| --- | --- | --- |
| 400 | `invalid_request`, `invalid_json` | Malformed request |
| 400 | `unsupported_parameter` | A field Relay does not support |
| 400 | `invalid_image`, `unsupported_image_type`, `image_too_large`, `too_many_images` | See [images](guides/images.md#what-is-accepted) |
| 400 | `invalid_encrypted_content` | A reasoning item is not as Relay returned it |
| 400 | `no_compatible_model` | No model of the policy can serve this request |
| 400 | `provider_rejected_request` | The provider refused it as invalid |
| 400 | `content_policy_violation` | The provider refused the content |
| 400 | `end_user_required` | A budget per end user applies and the request names none |
| 401 | `invalid_api_key` | Missing, unknown, expired or revoked |
| 402 | `budget_exceeded` | The highest possible cost does not fit |
| 403 | `scope_missing`, `model_not_allowed`, `project_not_allowed`, `end_user_not_allowed` | The key may not do this |
| 404 | `model_not_found` | No such alias or model |
| 413 | `request_too_large` | Over `RELAY_MAX_BODY_BYTES`, or `RELAY_MAX_IMAGE_BODY_BYTES` with images |
| 429 | `rate_limit_exceeded` | Wait for `Retry-After` |
| 429 | `request_exceeds_token_limit` | Larger than the whole bucket; waiting does not help |
| 403, 429 | `tool_not_allowed`, `tool_quota_exceeded` | The [tool](guides/tools.md) is not granted, or its calls for today are used up |
| 409, 502, 504 | `tool_changed`, `tool_failed`, `tool_unavailable`, `tool_result_too_large`, `tool_timeout` | What the tool's server did |
| 400, 415 | `document_unreadable`, `document_encrypted`, `document_too_complex`, `document_type_unsupported` | The document cannot be read |
| 429 | `deployment_quota_exceeded` | The quotas you entered for every eligible provider are used up |
| 500 | `internal_error` | A bug in Relay |
| 400 | `guardrail_blocked` | An enforced [guardrail](guides/guardrails.md) does not allow the request or the answer. `details` names the rule |
| 501 | `engine_unsupported` | The Python engine has no Responses API, takes no images and does not enforce the controls new in 0.5.0. It has no semantic cache and runs no simulations |
| 502 | `invalid_structured_output` | Responses only: JSON was asked for and the provider's answer is not JSON |
| 502 | `provider_error` | Every attempt failed |
| 503 | `no_eligible_provider`, `provider_rate_limited` | Nobody can answer now |
| 503 | `overloaded` | The gateway holds as many requests or images as it may |
| 503 | `rate_limiter_unavailable` | Redis is down |
| 503 | `accounting_unavailable`, `auth_unavailable` | PostgreSQL is down |
| 504 | `provider_timeout`, `deadline_exceeded` | Too slow |
| 504 | `report_timeout` | A cost report or forecast of the dashboard API took more than 60 seconds. Choose a shorter period |

`error.details.attempts` lists what was tried.

## Operations

| Endpoint | Purpose |
| --- | --- |
| `GET /health/live` | The process runs |
| `GET /health/ready` | PostgreSQL and Redis answer; 503 otherwise |
| `GET /metrics` | Prometheus; needs `RELAY_METRICS_TOKEN` if one is set |

## Reading with a key

For keys with the scope `read`, used by [the relay command](guides/cli.md). At most 120 calls a minute per key.
Answers contain no prompts, credentials, members or other keys.

| Endpoint | Purpose |
| --- | --- |
| `GET /api/client/me` | This key: team, scopes, models, expiry, budgets. Any key may ask |
| `DELETE /api/client/me` | Revoke this key, and no other. Any key may do it |
| `GET /api/client/providers` | Deployments and their state |
| `GET /api/client/models` | Models and aliases, and which of them this key can call |
| `GET /api/client/usage?range=24h&mine=false` | Requests, tokens and cost by model; `1h`, `24h`, `7d`, `30d` |
| `GET /api/client/requests/{id}` | Status, model, tokens, cost and timing of one request |
| `GET /api/client/costs?range=30d&by=model` | [Spending](guides/costs.md) by a dimension, with what is estimated or unknown |
| `GET /api/client/forecast` | Month end, budgets, unusual days. Without enough history, `month.state` says so and there is no estimate |
| `GET /api/client/semantic-caches?days=30` | What the semantic cache found, saved and cost |
| `GET /api/client/simulations`, `/{id}`, `/{id}/requests` | [Simulations](guides/simulations.md) and their results |

With the scope `keys`, `POST /api/client/keys` makes [a key for one task](guides/keys-and-ceilings.md#keys-for-one-task).

With the scope `import`, `POST /api/client/imported-usage` adds [usage measured elsewhere](guides/imported-usage.md).

With the scope `simulate`, `POST /api/client/simulations` starts a simulation and `POST /api/client/simulations/{id}/cancel` stops one.

`POST /mcp` answers the same questions to assistants, see [the MCP server](guides/mcp.md).

## Dashboard API

`/api/*` serves the web application with a session cookie, an `X-CSRF-Token` header and an Origin
check on every change. It is not a stable public interface. Permissions are in
[security.md](security.md).

Provider management is under `/api/teams/{team}/providers`:

| Route | Purpose |
| --- | --- |
| `GET /presets` | Known providers and what they need |
| `POST /validate` | Check a connection before saving it. Free |
| `POST /` , `PATCH /{id}`, `DELETE /{id}` | Create, change, delete a deployment |
| `PUT /{id}/credential` | Replace the key. No route returns one |
| `POST /{id}/test` | Check a saved connection. Free |
| `POST /{id}/discover`, `GET /{id}/available-models` | Refresh and read the provider's model list |
| `GET /{id}/changes`, `POST /{id}/changes/apply` | Differences between the list and configured models |
| `POST /{id}/import`, `/{id}/models/...` | Add and change models and their prices |
| `GET /{id}/diagnostics`, `/incidents`, `/activity` | State, breaker, errors; audit entries |

`GET /api/teams/{team}/analytics/deployments` compares deployments from recorded requests.
