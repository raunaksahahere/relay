# Providers

Add a provider on the Providers page, then enable the models it should serve. Credentials are
encrypted before they are stored and are never shown again.

| Provider | Credential | Status |
| --- | --- | --- |
| OpenAI (Chat Completions) | API key | Tested against recorded response shapes, **not against the live service** |
| Anthropic (Messages) | API key | Tested against recorded response shapes, **not against the live service** |
| Ollama | none; base URL | Tested live with `qwen3:4b` (`make test-live MODEL=qwen3:4b`) |
| Simulated | none | For the demo, tests and Failover Lab. Every answer is marked simulated |

## OpenAI and Anthropic

Create a key with the provider, enter it on the Providers page and use the health check. These
calls cost money: set a [budget](api-reference.md) first.

## Ollama

`docker compose --profile ollama up -d` runs one beside Relay (base URL `http://ollama:11434`); pull
a model with `docker compose exec ollama ollama pull <model>`. For Ollama on the host use
`http://host.docker.internal:11434` and start it with `OLLAMA_HOST=0.0.0.0`, keeping the port
closed to other machines. Local models cost nothing in the ledger.

## Base URLs

A provider URL must use a host in `RELAY_PROVIDER_HOST_ALLOWLIST`. Redirects are not followed.
