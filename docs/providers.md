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

Three OpenAI models take function tools only through the Responses API, which Relay does not use.
Anthropic has no embeddings. For OpenAI requests with tools, Relay sends
`reasoning_effort: "none"`, which Chat Completions requires.

## OpenAI and Anthropic

Create a key with the provider, enter it on the Providers page and use the health check. These
calls cost money: set a [budget](api-reference.md) first.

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
