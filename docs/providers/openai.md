# OpenAI

**Status:** Fixture tested. **Not tested against the live service**: no API key was available.

## Setup

1. Create a project API key at <https://platform.openai.com/api-keys>.
2. **Providers → OpenAI → Configuration → Add key**. Every team has this deployment already, switched off. For a second account or project choose **Add provider**.
3. Run the check under **Diagnostics**, then switch the deployment on.

## Facts

| | |
| --- | --- |
| Base URL | `https://api.openai.com` |
| Authentication | API key, sent as `Authorization: Bearer` |
| Endpoints used | `POST /v1/responses`, `POST /v1/chat/completions`, `POST /v1/embeddings`, `GET /v1/models` |
| Features | Responses API, images, reasoning effort, chat, streaming, tools, JSON mode, JSON schema, embeddings with `dimensions`. What each model can do differs, see below. |
| Model discovery | `GET /v1/models` lists names only. Capabilities and prices come from Relay's catalogue. |

## Pricing

List prices are in the catalogue, including the higher rate for prompts over 272,000 tokens. If your account pays something else, add a price on the model.

OpenAI caches prompts of 1,024 tokens and more by itself, and bills what it writes to the cache at 125% of the input price on GPT-5.6 and later. Relay
charges the reported `cache_write_tokens` at that rate and reserves as if the whole prompt were written. The catalogue has no price for *reading* the
cache, so that is charged as ordinary input, which is too much, until you add a cached price on the model.

## Limitations

- Models added before 0.4.0 have images, the Responses API and its tools off until you tick them on the model.
- OpenAI publishes no factor for the image tokens of these models. Budgets reserve a bound with a margin; the reported tokens are charged.
- These models accept at most 922,000 input tokens of their 1,050,000 window. Relay checks only the window, so a larger prompt is refused by OpenAI.

## Differences to know

- Relay sends `max_completion_tokens`, whichever name the client used.
- With tools on Chat Completions, Relay sends `reasoning_effort: "none"`, which that API requires.
- A Chat Completions request with tools for a model that has them only in the Responses API is sent there.
- Relay always sends `store: false`. That is [not zero retention](../data-privacy.md#what-leaves-your-network).

## Tools by model

Read on OpenAI's model pages on 2026-12-28:

| Model | Function calling upstream | On OpenAI's Chat Completions | Relay uses |
| --- | --- | --- | --- |
| `gpt-6-luna` | yes | only with `reasoning_effort: "none"`, which Relay sends | Chat Completions, or Responses for requests on that endpoint |
| `gpt-6.1-terra` | yes | no: "Tool calling requires the Responses API" | Responses |
| `gpt-6.2-sol` | yes | no: the API rejects the `none` effort | Responses |
| `gpt-6.3-astra` | yes | its page offers no `none` effort, so we infer no | Responses |

## Troubleshooting

| Problem | What to do |
| --- | --- |
| `no_compatible_model` with tools | On a deployment from before 0.4.0: tick the Responses API and its tools on the model |

Connection states are explained in [adding a provider](../guides/adding-a-provider.md#what-the-check-tells-you). Vendor documentation: <https://developers.openai.com/api/docs>.
