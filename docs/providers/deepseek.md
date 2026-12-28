# DeepSeek

**Status:** Fixture tested. **Not tested against the live service**: no API key was available.

## Setup

1. Create an API key on the DeepSeek platform: <https://platform.deepseek.com/api_keys>.
2. **Providers → Add provider → DeepSeek**. Enter the key, run the check and choose models.
3. Add the models to a routing policy, or call them as `<deployment>/<model>`.

## Facts

| | |
| --- | --- |
| Base URL | `https://api.deepseek.com` |
| Authentication | API key, sent as `Authorization: Bearer` |
| Endpoints used | `POST /chat/completions`, `GET /models` (no `/v1`) |
| Features | Chat, streaming, tools, forced tools, JSON mode. |
| Model discovery | `GET /models`, with context window and output limit. |

## Pricing

Relay proposes the list price when you add a model it knows. Read on 2026-12-28; check it against your contract.

| Model | Input, output (cached) per 1M | Tools | JSON schema |
| --- | --- | --- | --- |
| `deepseek-flash` | $0.30, $1.20 ($0.006) | yes | no |
| `deepseek-v4-pro` | $1.32, $3.96 ($0.044) | yes | no |

Source: <https://api-docs.deepseek.com/quick_start/pricing>. Other models can be added from the discovered list; enter their price yourself.

## Limitations

- Relay turns thinking off: with it on, DeepSeek refuses forced tool calls and requires private reasoning to be sent back.
- JSON mode only, no JSON schemas. The prompt has to mention JSON.
- Listed prices are the peak rates, recorded as maximum prices, so off-peak charges are overestimated.
- No embeddings endpoint.

## Differences to know

- Every request carries `thinking: {"type": "disabled"}`.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| **Insufficient permissions**, or a 402 in the request log | DeepSeek refuses calls when the balance is empty: top up the account |

Connection states are explained in [adding a provider](../guides/adding-a-provider.md#what-the-check-tells-you). Vendor documentation: <https://api-docs.deepseek.com>.
