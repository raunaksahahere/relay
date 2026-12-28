# LM Studio

**Status:** Fixture tested. **Not tested against a real server**.

## Setup

1. Load a model and start the server on the network: `lms server start --bind 0.0.0.0`, or **Serve on Local Network** in the app.
2. Turn on authentication and create an API token, because other machines can now reach it.
3. **Add provider → LM Studio**, keep `http://host.docker.internal:1234/v1`, enter the token and choose the model.

## Facts

| | |
| --- | --- |
| Base URL | `http://host.docker.internal:1234/v1` |
| Authentication | None, or a bearer token |
| Endpoints used | `POST /v1/chat/completions`, `POST /v1/embeddings`, `GET /v1/models`, `GET /api/v0/models` |
| Features | Chat, streaming, JSON schema, embeddings. Tools on models that support them, after you turn them on. |
| Model discovery | `GET /api/v0/models`, LM Studio's own list, which has the type and the context length. If it is missing, `GET /v1/models`. |

## Pricing

Set to free when you add it.

## Limitations

- JSON schemas are documented, JSON mode is not.
- Token counts of streamed answers may be estimates.

## Differences to know

- The compatibility settings can be changed under **Configuration**.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| **Unreachable** | The server listens on localhost only: bind it to `0.0.0.0` |
| `no_compatible_model` with `json_object` | Ask for a JSON schema instead |

Connection states are explained in [adding a provider](../guides/adding-a-provider.md#what-the-check-tells-you). Vendor documentation: <https://lmstudio.ai/docs>.
