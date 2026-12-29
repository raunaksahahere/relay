# The Messages API

`POST /v1/messages` accepts a documented part of Anthropic's Messages API. Anthropic's libraries work with a changed address:

```python
from anthropic import Anthropic

client = Anthropic(base_url="http://localhost:8000", api_key="relay_sk_…")   # no /v1
message = client.messages.create(
    model="relay/auto", max_tokens=300, messages=[{"role": "user", "content": "Hello"}]
)
```

The key goes in `x-api-key` or `Authorization: Bearer`. The header `anthropic-version` is required: `2026-10-21` or `2023-06-01`.
Routing, limits, budgets, fallback and the request log work as on the other endpoints. Answers are not cached by Relay.

## Native and translated

- An **Anthropic** model gets the request as it came, except for the model name, with your `anthropic-version` and `anthropic-beta`. The
  answer and its events also pass unchanged, thinking and signatures included.
- **Any other model** gets a translation, and only if nothing is lost. Otherwise the model is skipped, and if none is left
  the answer is `no_compatible_model` with the reason. `X-Relay-Upstream-Api` says which it was: `messages` or `chat`.

| | Anthropic models | Others |
| --- | --- | --- |
| System prompt, text, PNG and JPEG images as base64 | Yes | Yes |
| Tools, `tool_choice`, parallel calls, text results | Yes | Yes |
| `output_config.format` with a JSON schema | Yes | Yes |
| `cache_control`, `metadata` | Yes | Ignored: hints that do not change the answer |
| Thinking, effort, task budgets | Yes | No |
| `stop_sequences`, `top_p`, `top_k` | Yes | No |
| Images in tool results, a prefilled answer, system messages between others | Yes | No |
| `is_error` results | Yes, as sent | Translated: the text begins `Error:` |
| Deferred tools, Anthropic's bash, text editor and memory tools (the client runs them) | Yes | No |
| `context_management` that clears old tool uses or thinking | Yes | No |

Refused for every model: server tools such as web search and code execution, documents, images by URL or file ID, compaction,
`speed`, `inference_geo`, and any field Relay does not know. Some change the price, others make Anthropic fetch or run something.
From version `2026-10-21` on, `temperature`, `top_p` and `top_k` are refused, as Anthropic does.

`"relay": {"strategy": …}` works as for chat.

## Counting tokens

`POST /v1/messages/count_tokens` costs nothing. With an Anthropic model first in line its own count is returned. Otherwise the
number is Relay's **estimate**: the header `X-Relay-Token-Count` says `estimate`, and the answer has `"relay": {"estimated": true}`.

## Streaming

Events have Anthropic's names and order. After the first event Relay never switches provider and never starts again. If the
provider fails then, the stream ends with an `error` event, without `message_stop`.

## Cost

- Cache writes cost 1.25 times the input price for five minutes and twice for an hour. Both are reserved before the request and charged as
  the provider reports them. Cached reads have their own price; a model without one is charged the full input price.
- Prices of cached reads are in the catalogue from 0.5.0. Models of an existing team keep their prices until an administrator changes them.
- When a stream breaks, the input that Anthropic had already reported is charged, plus an estimate of the output seen so far.

## Errors

```json
{"type": "error", "error": {"type": "invalid_request_error", "message": "…"}, "request_id": "…", "relay": {"code": "…", "param": null}}
```

A message from Anthropic about the request keeps its wording, because clients act on it. When an attempt may have been charged, the
answer carries `x-should-retry: false`, so that Anthropic's libraries do not send the request a second time.
