# OpenAI-compatible endpoint

**Status:** Fixture tested, and tested from the dashboard and the official OpenAI clients against Relay's simulated model server. Whether *your* endpoint works is for the check and a test request to show.

## Setup

1. Have the host approved, unless it already is: [custom endpoints](../guides/custom-endpoints.md).
2. **Add provider → OpenAI-compatible endpoint**. The base URL is what comes before `/chat/completions`.
3. Choose how it signs in, run the check, add models with their price and what they can do.

## Facts

| | |
| --- | --- |
| Base URL | Yours. If it does not end in a version such as `/v1`, Relay adds `/v1`; choose **Add nothing** if the server has none |
| Authentication | Bearer, `api-key` header, `x-api-key` header, or none (approved local hosts only) |
| Endpoints used | `/chat/completions`, `/embeddings` and `/models` under the base URL |
| Features | Plain and streamed chat. Everything else is off until you state it. |
| Model discovery | `GET /models`. If there is none, the status is **Unsupported protocol**; add models by hand and send a test request. |

## Pricing

Required before a model can be switched on: a price, a maximum, or free.

## Limitations

- Images and a native Responses API are off. If the endpoint has them, switch them on in the deployment's compatibility settings and on the model; this has not been tried with a real server.
- Relay assumes only plain chat until you say what the endpoint supports.

## Differences to know

- If the endpoint differs, change its [compatibility settings](../guides/custom-endpoints.md#when-an-endpoint-differs).

## Troubleshooting

| Problem | What to do |
| --- | --- |
| **Invalid response** | The URL is a web page or another service. Try it with `/v1` |
| 400 `Unrecognized field` | Change the compatibility setting for that field |

Connection states are explained in [adding a provider](../guides/adding-a-provider.md#what-the-check-tells-you).
