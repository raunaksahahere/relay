# Anthropic

**Status:** Fixture tested. **Not tested against the live service**: no API key was available.

## Setup

1. Create an API key at <https://platform.claude.com/settings/keys>.
2. **Providers → Anthropic → Configuration → Add key**. Every team has this deployment already, switched off.
3. Run the check under **Diagnostics**, then switch the deployment on.

## Facts

| | |
| --- | --- |
| Base URL | `https://api.anthropic.com` |
| Authentication | API key, sent as `x-api-key` |
| Endpoints used | `POST /v1/messages`, `POST /v1/messages/count_tokens`, `GET /v1/models` |
| Features | Chat, streaming, tools (streamed too), parallel tools, JSON schema. No JSON mode without a schema and no embeddings. |
| Model discovery | `GET /v1/models`, all pages, with the context window and output limit of each model. |

## Pricing

List prices are in the catalogue, cached input included. Writing to the cache costs 1.25 times the input price, for one hour twice. If your account pays something else, add a price on the model.

## Limitations

- Images: PNG and JPEG, at most 20 per request and 8,000 pixels per side. Models added before 0.4.0 have them off. `detail` other than `auto` is not available.
- Thinking, effort and prompt caching are available through [`/v1/messages`](../guides/messages-api.md) only.
- The [Responses API](../guides/responses-api.md) is translated: no `reasoning.effort` and no reasoning items.
- `claude-opus-5-6` and `claude-sonnet-5-6` do not accept a forced tool choice; `claude-haiku-5-5` does.

## Differences to know

- Translated from OpenAI's format to the Messages API: system messages, tool results and stop reasons move.
- Claude can end a structured answer with `schema_enforcement_failed`. Relay reports `finish_reason: "length"` and does not cache it. Use the content, and run tool calls, only when the reason is `stop` or `tool_calls`.
- Claude sends nothing Relay forwards while it thinks. A long pause can reach `RELAY_STREAM_IDLE_TIMEOUT_MS` (30 s).

## Troubleshooting

| Problem | What to do |
| --- | --- |
| "Provider stream stalled" | Raise `RELAY_STREAM_IDLE_TIMEOUT_MS` |

Connection states are explained in [adding a provider](../guides/adding-a-provider.md#what-the-check-tells-you). Vendor documentation: <https://platform.claude.com/docs>.
