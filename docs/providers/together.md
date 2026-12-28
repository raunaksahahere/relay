# Together AI

**Status:** Fixture tested. **Not tested against the live service**: no API key was available.

## Setup

1. Create an API key in the Together dashboard: <https://api.together.ai/settings/api-keys>.
2. **Providers → Add provider → Together AI**. Enter the key, run the check and choose models.
3. Add the models to a routing policy, or call them as `<deployment>/<model>`.

## Facts

| | |
| --- | --- |
| Base URL | `https://api.together.ai/v1` |
| Authentication | API key, sent as `Authorization: Bearer` |
| Endpoints used | `POST /v1/chat/completions`, `GET /v1/models`. `POST /v1/embeddings` for a model on a dedicated endpoint |
| Features | Chat, streaming, tools with automatic choice, JSON mode, JSON schema. |
| Model discovery | `GET /v1/models`. Together does not document the fields, so Relay relies on names only and proposes nothing else. |

## Pricing

Relay proposes the list price when you add a model it knows. Read on 2026-12-28; check it against your contract.

| Model | Input, output (cached) per 1M | Tools | JSON schema |
| --- | --- | --- | --- |
| `deepseek-ai/DeepSeek-V4.1-Flash` | $0.30, $1.20 ($0.006) | yes | yes |
| `MiniMaxAI/MiniMax-M3.1-Flash` | $0.15, $0.60 ($0.015) | yes | yes |
| `moonshotai/Kimi-K3.1-Pro` | $2.00, $10.00 ($0.20) | yes | yes |
| `Qwen/Qwen3.5-9B` | $0.17, $0.25 | yes | yes |
| `zai-org/GLM-5.3` | $1.26, $3.96 ($0.234) | yes | yes |
| `zai-org/GLM-5.3-Flash` | $0.15, $0.50 ($0.03) | yes | yes |
| `meta-models/Muse-Glimmer-30B` | $0.35, $1.50 ($0.04) | yes | yes |

Source: <https://docs.together.ai/docs/serverless-models>. Other models can be added from the discovered list; enter their price yourself.

## Limitations

- Forcing a tool call and parallel_tool_calls are not documented, so Relay refuses them.
- Embedding models need a dedicated endpoint: add its model by hand.

## Differences to know

- If a stream ends without token counts, Relay estimates them and marks the cost as estimated.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| `no_compatible_model` with `tool_choice: "required"` | Not documented by Together. If you have confirmed it for your model, override **Forced tool choice** on the model |

Connection states are explained in [adding a provider](../guides/adding-a-provider.md#what-the-check-tells-you). Vendor documentation: <https://docs.together.ai>.
