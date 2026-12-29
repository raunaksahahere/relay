# Azure OpenAI

**Status:** Fixture tested. **Not tested against the live service**: no account was available.

## Setup

1. Deploy a model in your Azure OpenAI or Foundry resource. The name you give the deployment is what Relay calls.
2. Copy the resource's address and one of its two keys.
3. **Providers → Add provider → Azure OpenAI**. Enter `https://<resource>.openai.azure.com/openai/v1` and the key, and run the check.
4. Add each deployment by hand: its name, context window, what it supports, and your price.

## Facts

| | |
| --- | --- |
| Base URL | `https://<resource>.openai.azure.com/openai/v1` or `https://<resource>.services.ai.azure.com/openai/v1`. Nothing else is accepted, so the key cannot be sent to another host |
| Authentication | Resource key, sent as `api-key`. Entra ID tokens and managed identity are not supported |
| Endpoints used | `POST /chat/completions`, `/responses`, `/embeddings`; `GET /models` to check the key |
| API version | `v1`, which needs no `api-version` |

## Limitations

- **Deployments are not listed.** Azure lists the models that could be deployed, not what you have deployed, so Relay shows no list.
- **No prices.** They depend on region, deployment type and contract. A model stays off until you enter one.
- **Resource keys only.** Microsoft Entra ID, including managed and workload identity, is not supported. Those sign in with a token that expires, and
  Relay stores a fixed credential: a token pasted as the key would work until it expired and then fail.
- **Azure Government and other sovereign clouds are not accepted.** Only the two public-cloud addresses above are.
- Relay does not send `reasoning_effort` to Chat Completions here, because it cannot know which model is behind a deployment. Reasoning models that need
  another setting for tools are better marked for the Responses API.
- **Private endpoints**: a name matched by the built-in `*.openai.azure.com` may only lead to public addresses. For a private one the operator
  adds the exact host name to `RELAY_PROVIDER_HOST_ALLOWLIST`.

## Differences to know

- Azure filters content. A blocked prompt is refused with `content_filter`, which Relay reports as a content policy error and does not try elsewhere. An
  answer that is cut off ends with `finish_reason: content_filter`. The filter's scores are not passed on.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| `DeploymentNotFound` | Use the deployment's name, not the model's. A new deployment can take some minutes |
| "The base URL has to look like" | Take the address from the resource's page and end it with `/openai/v1` |

Facts from [the v1 API](https://learn.microsoft.com/en-us/azure/foundry/openai/api-version-lifecycle) and
[its specification](https://github.com/Azure/azure-rest-api-specs/blob/main/specification/ai/data-plane/OpenAI.v1/azure-v1-v1-generated.json), read on 2026-12-29.
