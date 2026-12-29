# Amazon Bedrock

**Status:** Fixture tested. **Not tested against the live service**: no account was available.

Relay uses Bedrock's OpenAI-compatible Chat Completions API.

## Setup

1. Create an Amazon Bedrock API key. Its identity needs `bedrock:InvokeModel`, `bedrock:InvokeModelWithResponseStream` for streaming, and
   `bedrock:GetInferenceProfile` if you call a model through an inference profile (an ID that starts with a region group such as `us.` or `global.`).
2. **Providers → Add provider → Amazon Bedrock**. Enter `https://bedrock-runtime.<region>.amazonaws.com/openai/v1` and the key.
3. Add each model by hand under its Bedrock ID, such as `openai.gpt-oss-120b-1:0`, with what its model card says and the price in your region.
4. Send one test request. It is the first proof that the key works.

## Facts

| | |
| --- | --- |
| Base URL | `https://bedrock-runtime.<region>.amazonaws.com/openai/v1`. Nothing else is accepted |
| Authentication | Bedrock API key, sent as `Authorization: Bearer` |
| Endpoint used | `POST /chat/completions` |

## Limitations

- **The check cannot test the key**, because this address has no list of models. The check says "does not list its models", which is expected.
- **Only models that Bedrock offers through Chat Completions.** Its model cards say which.
- **Bedrock API keys only.** AWS access keys, IAM roles and temporary credentials, which sign each request with SigV4, are not supported.
- **Key lifetime.** AWS [recommends short-term keys for production](https://docs.aws.amazon.com/bedrock/latest/userguide/api-keys.html) and offers
  long-term keys for exploration. A short-term key lasts at most 12 hours and Relay cannot renew it, so with Relay you either use a long-term key,
  with an expiry and narrow permissions, or replace the provider's key yourself before it ends. If your policy forbids long-term keys, this preset
  does not fit yet.
- Only the `bedrock-runtime` address is accepted, not `bedrock-mantle` or the FIPS hosts.
- No Responses API through Relay: Bedrock documents it for some models only. No embeddings and no images here.
- AWS refers to OpenAI's documentation for most request fields. Relay follows that, but has not seen each field work on Bedrock.
- Bedrock Guardrails are not applied by Relay.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| 403 on the first request | The identity behind the key lacks one of the two permissions, or the model is not enabled for the account |
| `UnknownOperationException` | Expected for the list of models. For requests, check that the address ends with `/openai/v1` |

Facts from [Chat Completions](https://docs.aws.amazon.com/bedrock/latest/userguide/inference-chat-completions.html) and
[endpoints](https://docs.aws.amazon.com/bedrock/latest/userguide/endpoints.html), read on 2026-12-28.
