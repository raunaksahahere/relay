# relay-gateway-sdk

A small typed client for the Relay gateway.

```python
from relay_sdk import Relay

with Relay(api_key="...", base_url="http://localhost:8000") as client:
    answer = client.chat(model="relay/auto", messages=[{"role": "user", "content": "Hello"}])
    print(answer.content, answer.provider, answer.usage.total_tokens, answer.cost)
```

Streaming yields text, then one last chunk with usage and cost:

```python
for chunk in client.stream(model="relay/auto", messages=messages):
    print(chunk.content, end="")
    if chunk.response:
        print("\n", chunk.response.cost)
```

Tools: Relay returns the calls, your code runs them.

```python
answer = client.chat("relay/auto", messages, tools=tools)
if answer.tool_calls:
    messages.append(answer.message)
    for call in answer.tool_calls:
        messages.append({"role": "tool", "tool_call_id": call.id, "content": run(call)})
    answer = client.chat("relay/auto", messages, tools=tools)
```

`answer.message` also carries `extra_content`, which Gemini needs back to continue after a tool call.

`response_format` takes OpenAI's `json_object` and `json_schema` forms. Relay does not check the
answer against your schema.

Images go inline, as PNG or JPEG bytes:

```python
from relay_sdk import image_part, text_part

photo = Path("photo.png").read_bytes()
content = [text_part("What is this?"), image_part(photo)]
answer = client.chat("relay/auto", [{"role": "user", "content": content}])
```

The Responses API, with the same routing, limits and budgets:

```python
from relay_sdk import input_image, input_text

turn = {"role": "user", "content": [input_text("What is this?"), input_image(photo)]}
answer = client.respond("relay/auto", [turn], effort="low", max_output_tokens=500)
print(answer.text, answer.provider, answer.upstream_api, answer.usage.reasoning_tokens)

# Relay stores no responses: to go on, send the output back.
history = [turn, *answer.output, {"role": "user", "content": "And in one word?"}]
for event in client.stream_response("relay/auto", history):
    print(event.text, end="")
```

To cancel a stream, close its iterator. Relay then cancels the provider's call. A `Response` has no
`cost`, because that API's answers have no place for it; look the request up by `request_id`.

Embeddings (the key needs the `embeddings` scope):

```python
result = client.embed("openai/text-embedding-3-small", ["first", "second"])
print(len(result.embeddings[0]), result.cost)
```

- `AsyncRelay` has the same methods for `asyncio`.
- `api_key` and `base_url` default to `RELAY_API_KEY` and `RELAY_BASE_URL`.
- `cost`, where there is one, is a `Decimal` in US dollars.
- Errors derive from `RelayError`: `AuthenticationError`, `BudgetExceededError`,
  `RateLimitError` (with `retry_after`), `ProviderError`, `APIConnectionError`, and
  `StreamInterruptedError` (with the `partial` text).
- The client does not retry. The gateway already does so where a repeat is safe.

The package is not published to PyPI. Its distribution is called `relay-gateway-sdk`, because
`relay-sdk` there belongs to another project; you still write `from relay_sdk import Relay`. Install it from this directory:
`uv pip install ./packages/python-sdk`. Runnable programs are in [`examples/`](../../examples).
