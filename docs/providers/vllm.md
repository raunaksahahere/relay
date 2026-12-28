# vLLM

**Status:** Fixture tested. **Not tested against a real server**.

## Setup

1. Start the server where Relay can reach it: `vllm serve Qwen/Qwen3.5-9B --host 0.0.0.0 --api-key KEY`. For tools add `--enable-auto-tool-choice --tool-call-parser <parser>`.
2. Same machine as Relay: nothing more. Another machine: add `RELAY_PROVIDER_LOCAL_HOSTS=gpu-box:8000` to `.env` and run `make up`.
3. **Add provider → vLLM**, enter the URL, the key if you set one, and choose the model.

## Facts

| | |
| --- | --- |
| Base URL | `http://host.docker.internal:8000/v1` |
| Authentication | None, or a bearer key when started with `--api-key` |
| Endpoints used | `POST /v1/chat/completions`, `POST /v1/embeddings`, `GET /v1/models` |
| Features | Chat, streaming, JSON mode, JSON schema. Tools and embeddings depend on the model and the flags. |
| Model discovery | `GET /v1/models`, with the context length. |

## Pricing

Set to free when you add it. Enter a price of your own to account for hardware.

## Limitations

- What a model can do depends on how the server was started, so tools stay off until you turn them on.
- --api-key protects only the /v1 paths.

## Differences to know

- The compatibility settings can be changed under **Configuration**, for older versions or unusual builds.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| 400 with tools | The server lacks `--enable-auto-tool-choice` or the right `--tool-call-parser` |
| **Unreachable** | Start with `--host 0.0.0.0` and approve the host |

Connection states are explained in [adding a provider](../guides/adding-a-provider.md#what-the-check-tells-you). Vendor documentation: <https://docs.vllm.ai>.
