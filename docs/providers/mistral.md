# Mistral

**Status:** Fixture tested. **Not tested against the live service**: no API key was available.

## Setup

1. Create an API key in Mistral's console: <https://console.mistral.ai/api-keys>.
2. **Providers → Add provider → Mistral**. Enter the key, run the check and choose models.
3. Add the models to a routing policy, or call them as `<deployment>/<model>`.

## Facts

| | |
| --- | --- |
| Base URL | `https://api.mistral.ai/v1` |
| Authentication | API key, sent as `Authorization: Bearer` |
| Endpoints used | `POST /v1/chat/completions`, `POST /v1/embeddings`, `GET /v1/models` |
| Features | Chat, streaming, tools, forced and parallel tools, JSON mode, JSON schema, embeddings. |
| Model discovery | `GET /v1/models`, with context length, tool support and deprecation dates. |

## Pricing

Relay proposes the list price when you add a model it knows. Read on 2026-12-28; check it against your contract.

| Model | Input, output (cached) per 1M | Tools | JSON schema |
| --- | --- | --- | --- |
| `mistral-large-latest` | $0.70, $2.10 ($0.07) | yes | yes |
| `mistral-small-latest` | $0.15, $0.60 | yes | yes |
| `ministral-14b-latest` | $0.20, $0.20 | yes | yes |
| `ministral-8b-latest` | $0.15, $0.15 | yes | yes |
| `ministral-3b-latest` | $0.10, $0.10 | yes | yes |
| `mistral-embed` | $0.10 | embeddings |  |

Source: <https://docs.mistral.ai/inference/pricing>. Other models can be added from the discovered list; enter their price yourself.

## Limitations

- Tool call IDs are rewritten to nine letters and digits on the way to Mistral.
- Thinking chunks are dropped from answers.

## Differences to know

- `tool_choice: "required"` is sent as `any`, and embedding `dimensions` as `output_dimension`.
- Tool results carry the function's name, which Mistral asks for.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| A tool call ID looks different from the one you sent | Mistral's own IDs are returned as they are; only IDs from other providers are rewritten, the same way each time |

Connection states are explained in [adding a provider](../guides/adding-a-provider.md#what-the-check-tells-you). Vendor documentation: <https://docs.mistral.ai>.
