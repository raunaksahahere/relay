# OpenRouter

**Status:** Fixture tested. **Not tested against the live service**: no API key was available.

## Setup

1. Create an API key on OpenRouter: <https://openrouter.ai/settings/keys>.
2. **Providers → Add provider → OpenRouter**. Enter the key, run the check and choose models.
3. Add the models to a routing policy, or call them as `<deployment>/<model>`.

## Facts

| | |
| --- | --- |
| Base URL | `https://openrouter.ai/api/v1` |
| Authentication | API key, sent as `Authorization: Bearer` |
| Endpoints used | `POST /api/v1/chat/completions`, `POST /api/v1/embeddings`, `GET /api/v1/models`, `GET /api/v1/key` |
| Features | Chat, streaming, and tools, JSON mode, JSON schema or embeddings where the model lists them. |
| Model discovery | `GET /api/v1/models` is public, so the key is checked with `GET /api/v1/key` first. The list has context, limits, supported parameters and prices. |

## Pricing

Prices come from the model list and are proposed when you add a model. Relay charges the amount OpenRouter reports for each request.

## Limitations

- OpenRouter picks the upstream provider. Relay records which one answered but cannot promise where data is processed.
- The configured price is sent as the highest price OpenRouter may accept. The charge is the cost OpenRouter reports.

## Differences to know

- Each request sends `allow_fallbacks: false`, `require_parameters: true` and your price as `max_price`, so OpenRouter cannot move to a dearer upstream or drop a parameter.
- The request log shows which company ran the model.
- Reasoning text is excluded from answers.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| "No endpoints found" | No upstream serves the model at your price with these parameters. Refresh the models and accept the new price |
| Prompts must stay in one region or company | Relay cannot promise that through OpenRouter. Use the provider directly |

Connection states are explained in [adding a provider](../guides/adding-a-provider.md#what-the-check-tells-you). Vendor documentation: <https://openrouter.ai/docs>.
