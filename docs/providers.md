# Providers

Add a provider on the Providers page, then enable the models it should serve. Credentials are
encrypted before they are stored and are never shown again.

| Provider | Credential | Status |
| --- | --- | --- |
| OpenAI (Chat Completions) | API key | Tested against recorded response shapes, **not against the live service** |
| Anthropic (Messages) | API key | Tested against recorded response shapes, **not against the live service** |
| Ollama | none; base URL | Chat, tools and JSON schema tested live with `qwen3:4b` (`make test-live MODEL=qwen3:4b`); embeddings only against fixtures |
| Simulated | none | For the demo, tests and Failover Lab. Every answer is marked simulated |

## Capabilities

Each model says what it can do. Routing skips it for requests that need more, and **unknown means
no**: a model you add yourself has tool calling and structured output off until you tick them
under **Capabilities** on the Providers page.

Catalogued defaults, from vendor documentation read on 2026-12-27:

| Models | Tools | Forced tool choice | JSON mode | JSON schema | Embeddings |
| --- | --- | --- | --- | --- | --- |
| `gpt-6-luna` | yes | yes | yes | yes | |
| `gpt-6.3-astra`, `gpt-6.2-sol`, `gpt-6.1-terra` | no | no | yes | yes | |
| `claude-opus-5-6`, `claude-sonnet-5-6` | yes | no | no | yes | |
| `claude-haiku-5-5` | yes | yes | no | yes | |
| `text-embedding-3-small`, `-large` | | | | | yes |
| Ollama models | per model | never | yes | yes | add the model yourself |
| Simulated | yes | yes | yes | yes | `sim-embed`, `sim-embed-local` |

This table is what **Relay** offers, not all a model can do upstream. Anthropic has no embeddings.

### OpenAI: upstream support and what Relay can use

Relay calls Chat Completions. Read on OpenAI's model pages on 2026-12-28:

| Model | Function calling upstream | Through Chat Completions | In Relay |
| --- | --- | --- | --- |
| `gpt-6-luna` | yes | only with `reasoning_effort: "none"`, which Relay sends | tools on |
| `gpt-6.1-terra` | yes | no: "Tool calling requires the Responses API" | tools off |
| `gpt-6.2-sol` | yes | no: the API rejects the `none` effort | tools off |
| `gpt-6.3-astra` | yes | its page offers no `none` effort, so we infer no | tools off |

All four serve Chat Completions and Responses, and all four support structured outputs. Using the
other three with tools needs a Responses API adapter, which Relay does not have. These models
accept at most 922,000 input tokens of their 1,050,000 window; Relay checks only the window, so
a larger prompt is refused by OpenAI.

### What has been verified

| Provider | Against recorded wire formats (fixtures) | Against the live service |
| --- | --- | --- |
| Simulated | yes | not applicable |
| OpenAI | chat, streaming, tools, formats, embeddings, errors | nothing: no API key |
| Anthropic | chat, streaming, tools, formats, errors | nothing: no API key |
| Ollama | chat, streaming, tools, formats, embeddings, errors | `qwen3:4b`: chat, streaming, fallback, tools, JSON schema. Not embeddings |

## OpenAI and Anthropic

Create a key with the provider, enter it on the Providers page and use the health check. These
calls cost money: set a [budget](api-reference.md) first.

Claude can end a structured answer with `schema_enforcement_failed`. Relay reports it as
`finish_reason: "length"` and does not cache it: parse the content, and run tool calls, only when
the reason is `stop` or `tool_calls`. Claude also sends nothing Relay forwards while it thinks, so
a long pause can reach `RELAY_STREAM_IDLE_TIMEOUT_MS` (30 s); raise it if streams end with
"Provider stream stalled".

## Ollama

`docker compose --profile ollama up -d` runs one beside Relay (base URL `http://ollama:11434`); pull
a model with `docker compose exec ollama ollama pull <model>`. For Ollama on the host use
`http://host.docker.internal:11434` and start it with `OLLAMA_HOST=0.0.0.0`, keeping the port
closed to other machines. Local models cost nothing in the ledger.

Tick **Tool calling** only for models Ollama reports as supporting tools (`ollama show <model>`).
For embeddings, pull an embedding model and add it with **Serves: Embeddings**.

Some reasoning models, `qwen3` among them, write their reasoning into the answer text because
Relay asks Ollama not to think (`think: false`). Ollama does this without Relay too.

## Base URLs

A provider URL must use a host in `RELAY_PROVIDER_HOST_ALLOWLIST`. Redirects are not followed.
