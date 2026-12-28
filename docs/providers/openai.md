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
| Endpoints used | `POST /v1/chat/completions`, `POST /v1/embeddings`, `GET /v1/models` |
| Features | Chat, streaming, tools, JSON mode, JSON schema, embeddings with `dimensions`. What each model can do differs, see below. |
| Model discovery | `GET /v1/models` lists names only. Capabilities and prices come from Relay's catalogue. |

## Pricing

List prices are in the catalogue, including the higher rate for prompts over 272,000 tokens. If your account pays something else, add a price on the model.

## Limitations

- Only `gpt-6-luna` can use tools: the others need the Responses API, which Relay does not have ([details](#tools-by-model)).
- These models accept at most 922,000 input tokens of their 1,050,000 window. Relay checks only the window, so a larger prompt is refused by OpenAI.

## Differences to know

- Relay sends `max_completion_tokens`, whichever name the client used.
- With tools, Relay sends `reasoning_effort: "none"`, which Chat Completions requires.

## Tools by model

Read on OpenAI's model pages on 2026-12-28:

| Model | Function calling upstream | Through Chat Completions | In Relay |
| --- | --- | --- | --- |
| `gpt-6-luna` | yes | only with `reasoning_effort: "none"`, which Relay sends | tools on |
| `gpt-6.1-terra` | yes | no: "Tool calling requires the Responses API" | tools off |
| `gpt-6.2-sol` | yes | no: the API rejects the `none` effort | tools off |
| `gpt-6.3-astra` | yes | its page offers no `none` effort, so we infer no | tools off |

## Troubleshooting

| Problem | What to do |
| --- | --- |
| `no_compatible_model` with tools | Use `gpt-6-luna`, or a model of another provider |

Connection states are explained in [adding a provider](../guides/adding-a-provider.md#what-the-check-tells-you). Vendor documentation: <https://developers.openai.com/api/docs>.
