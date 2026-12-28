# The Responses API

`POST /v1/responses` serves the **stateless** part of OpenAI's Responses API, with the same keys, policies,
failover, limits and budgets as Chat Completions. OpenAI's own clients work once the base URL is changed.

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="relay_sk_...")
answer = client.responses.create(model="relay/auto", input="Say hello", max_output_tokens=100, store=False)
print(answer.output_text)
```

```bash
curl -N http://localhost:8000/v1/responses \
  -H "Authorization: Bearer $RELAY_API_KEY" -H "Content-Type: application/json" \
  -d '{"model": "relay/auto", "input": "Say hello", "max_output_tokens": 100, "stream": true}'
```

Runnable: [`responses.py`](../../examples/responses.py), [`responses.mjs`](../../examples/responses.mjs).

## Continuing a conversation

Relay stores no responses. `store: true`, `previous_response_id`, `conversation` and `background` are refused.
Send the earlier input and output items again:

```python
history = [{"role": "user", "content": "Think of a number"}]
first = client.responses.create(model="relay/auto", input=history, store=False)
history += [item.model_dump(exclude_none=True) for item in first.output]
history.append({"role": "user", "content": "Double it"})
second = client.responses.create(model="relay/auto", input=history, store=False)
```

Function calls work the same way: append the output and one `function_call_output` per call.

## Native and translated

`X-Relay-Upstream-Api` tells how the provider was called.

- **`responses`**: the deployment has a Responses API and the model is marked for it. Today that is OpenAI, or an
  endpoint of your own for which an administrator switched it on. Relay always sends `store: false`.
- **`chat`**: Relay translates to the provider's chat API and builds the items and events itself. Text, images,
  functions and structured output come through.

| | Native | Translated |
| --- | --- | --- |
| Text, images, streaming, JSON formats | yes | yes, as far as the model can |
| Functions | yes | yes, except on Gemini, whose tool signatures have no place in this API |
| `reasoning.effort` | the values the model lists | no: such models are skipped (`no_responses`) |
| Encrypted reasoning items | yes | no |

The other direction exists too: a Chat Completions request with tools reaches an OpenAI model whose tools work only
in the Responses API.

## Reasoning

Private reasoning is never shown. If the provider returns an encrypted reasoning item, Relay passes it on with a mark that
names the deployment and model. Send it back unchanged; it can only continue there, so such a
request has no fallback to another model (`foreign_reasoning`). Remove the reasoning items to let another model take over.
A changed item is refused with `invalid_encrypted_content`.

`reasoning.summary` is not supported.

## Streaming

Events have OpenAI's names and a `sequence_number`. The stream ends with `response.completed`,
`response.incomplete` or `response.failed`; there is no `[DONE]`. Relay can change providers until the first output item,
and never after it: then a failure ends the stream with `response.failed`. To cancel, close the connection. Relay
cancels the provider's call and charges what was used, or an estimate marked as such.

## Cost

Answers contain no `relay` object. Take `X-Relay-Request-Id` and look the request up in the dashboard.
