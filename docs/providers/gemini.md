# Google Gemini

**Status:** Fixture tested. **Not tested against the live service**: no API key was available.

## Setup

1. Create a Gemini API key in Google AI Studio: <https://aistudio.google.com/apikey>.
2. **Providers → Add provider → Google Gemini**. Enter the key, run the check and choose models.
3. Add the models to a routing policy, or call them as `<deployment>/<model>`.

## Facts

| | |
| --- | --- |
| Base URL | `https://generativelanguage.googleapis.com` |
| Authentication | API key, sent as `x-goog-api-key`, never in the URL |
| Endpoints used | `models/{model}:generateContent`, `:streamGenerateContent`, `:batchEmbedContents` and `GET /v1beta/models`: the native API, not Google's OpenAI-compatible one |
| Features | Chat, streaming, tools (streamed too), forced tools, JSON mode, JSON schema, embeddings with a chosen size. |
| Model discovery | `GET /v1beta/models`, all pages, with token limits. Models that serve neither chat nor embeddings are left out. |

## Pricing

Relay proposes the list price when you add a model it knows. Read on 2026-12-28; check it against your contract.

| Model | Input, output (cached) per 1M | Tools | JSON schema |
| --- | --- | --- | --- |
| `gemini-4-carbon` | $4.00, $20.00 ($0.20) | yes | yes |
| `gemini-4-neon` | $3.00, $15.00 ($0.15) | yes | yes |
| `gemini-helium` | $1.50, $7.50 ($0.075) | yes | yes |
| `gemini-3.8-flash` | $0.75, $3.75 ($0.075) until 2027-01-01; then $1.50, $7.50 ($0.15) from 2027-01-01 | yes | yes |
| `gemini-3.6-flash` | $0.75, $3.75 ($0.075) until 2027-01-01; then $1.50, $7.50 ($0.15) from 2027-01-01 | yes | yes |
| `gemini-embedding-001` | $0.15 | embeddings |  |

Source: <https://aistudio.google.com/docs/pricing>. Other models can be added from the discovered list; enter their price yourself.

## Limitations

- Images: PNG and JPEG. Budgets count 2,240 tokens for each, an upper bound. Models added before 0.4.0 have them off.
- The [Responses API](../guides/responses-api.md) is translated and works without tools only: Gemini's tool signatures have no place in it.
- A conversation with tool calls made by another provider cannot continue on Gemini: it requires its own thought signatures.
- Tools and a JSON schema cannot be combined in one request: Google does not document the combination.
- Newer models ignore a custom temperature without saying so, so Relay treats it as unsupported on them.

## Differences to know

- Gemini attaches a signature to a tool call and wants it back. Relay returns it as `tool_calls[].extra_content.google.thought_signature`. Append the assistant message to the conversation **unchanged**, as the OpenAI and Relay clients do.
- Thinking tokens are billed as output tokens and counted as such.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| `no_compatible_model` when a conversation moves to Gemini | It contains tool calls another provider made. Start the tool exchange on Gemini, or keep it where it began |
| A temperature is refused | Google's newer models ignore it silently, so Relay skips them. Leave it out, or override **Custom temperature** on the model |

Connection states are explained in [adding a provider](../guides/adding-a-provider.md#what-the-check-tells-you). Vendor documentation: <https://aistudio.google.com/docs>.
