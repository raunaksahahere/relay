# Ollama

**Status:** Live tested on this version's code, see [releases/v0.3.0](../releases/v0.3.0.md#live-ollama).

## Setup

1. Pull a model: `ollama pull qwen3:4b`.
2. Bundled: `docker compose --profile ollama up -d`, base URL `http://ollama:11434`, and `docker compose exec ollama ollama pull <model>`. On the host: start Ollama with `OLLAMA_HOST=0.0.0.0`, keep the port closed to other machines, and use `http://host.docker.internal:11434`.
3. **Providers → Ollama → Models → Refresh models**, add the ones to serve and switch the deployment on.

## Facts

| | |
| --- | --- |
| Base URL | `http://host.docker.internal:11434` or your own (host must be [approved](../guides/custom-endpoints.md)) |
| Authentication | None |
| Endpoints used | `POST /api/chat`, `POST /api/embed`, `GET /api/tags`: the native API |
| Features | Chat, streaming, JSON mode, JSON schema, tools and embeddings on models that support them. |
| Model discovery | `GET /api/tags`: the models that are pulled. |

## Pricing

Free. The ledger records tokens at zero cost.

## Limitations

- Images need a model whose details list `vision`. Text has to come before the images in a message, because Ollama takes them separately.
- The [Responses API](../guides/responses-api.md) is translated: no `reasoning.effort` and no reasoning items.
- A tool choice cannot be forced.
- Tools are off until you turn them on. `ollama show <model>` says whether a model supports them.

## Differences to know

- Relay sends `think: false`. Some reasoning models, `qwen3` among them, then write their reasoning into the answer. Ollama does this without Relay too.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| **Unreachable** from Docker | Ollama listens on localhost only: set `OLLAMA_HOST=0.0.0.0` |
| The first request times out | The model is still loading. Raise the attempt timeout |

Connection states are explained in [adding a provider](../guides/adding-a-provider.md#what-the-check-tells-you). Vendor documentation: <https://docs.ollama.com>.
