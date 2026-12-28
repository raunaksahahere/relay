# Groq

**Status:** Fixture tested. **Not tested against the live service**: no API key was available.

## Setup

1. Create an API key in the Groq console: <https://console.groq.com/keys>.
2. **Providers → Add provider → Groq**. Enter the key, run the check and choose models.
3. Add the models to a routing policy, or call them as `<deployment>/<model>`.

## Facts

| | |
| --- | --- |
| Base URL | `https://api.groq.com/openai/v1` |
| Authentication | API key, sent as `Authorization: Bearer` |
| Endpoints used | `POST /openai/v1/chat/completions`, `GET /openai/v1/models` |
| Features | Chat, streaming, tools, forced tools, JSON mode. JSON schema on the GPT-OSS models. |
| Model discovery | `GET /openai/v1/models`, with context window and output limit. Inactive models are marked unavailable. |

## Pricing

Relay proposes the list price when you add a model it knows. Read on 2026-12-28; check it against your contract. Groq publishes no price for the Llama models ("contact sales"), so they cannot be switched on until you enter one.

| Model | Input, output (cached) per 1M | Tools | JSON schema |
| --- | --- | --- | --- |
| `openai/gpt-oss-120b` | $0.33, $0.71 | yes | yes |
| `openai/gpt-oss-20b` | $0.17, $0.36 | yes | yes |
| `llama-3.3-70b-versatile` | not published | yes | no |
| `llama-3.1-8b-instant` | not published | yes | no |

Source: <https://console.groq.com/docs/models>. Other models can be added from the discovered list; enter their price yourself.

## Limitations

- Structured outputs cannot be streamed or combined with tools.
- No embeddings endpoint.

## Differences to know

- Relay sends `max_completion_tokens`; Groq deprecated `max_tokens`.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| `no_compatible_model` with a schema | Turn off streaming and tools for that request, or allow another provider in the policy |

Connection states are explained in [adding a provider](../guides/adding-a-provider.md#what-the-check-tells-you). Vendor documentation: <https://console.groq.com/docs>.
