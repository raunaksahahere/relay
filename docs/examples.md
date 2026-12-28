# Examples

Create a key on the API keys page and `export RELAY_API_KEY=...`. In the demo, the models are
simulated.

## cURL

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $RELAY_API_KEY" -H "Content-Type: application/json" \
  -d '{"model": "relay/auto", "messages": [{"role": "user", "content": "Hello"}]}'
```

## OpenAI SDK for Python

```python
import os
from openai import OpenAI, APIStatusError

client = OpenAI(base_url="http://localhost:8000/v1", api_key=os.environ["RELAY_API_KEY"])
try:
    answer = client.chat.completions.create(
        model="relay/auto", messages=[{"role": "user", "content": "Hello"}]
    )
    print(answer.choices[0].message.content)
except APIStatusError as error:  # 401, 402 budget, 429 limit, 503 ...
    print(error.status_code, error.response.json()["error"]["code"])
```

## OpenAI SDK for JavaScript, streaming

```js
import OpenAI from "openai";

const client = new OpenAI({ baseURL: "http://localhost:8000/v1", apiKey: process.env.RELAY_API_KEY });
const stream = await client.chat.completions.create({
  model: "relay/auto",
  messages: [{ role: "user", content: "Hello" }],
  stream: true,
});
for await (const chunk of stream) process.stdout.write(chunk.choices[0]?.delta?.content ?? "");
```

## Tool calling

```python
import json

tools = [{"type": "function", "function": {
    "name": "get_weather",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
}}]
messages = [{"role": "user", "content": "Call get_weather for Pune"}]
reply = client.chat.completions.create(model="relay/auto", messages=messages, tools=tools).choices[0].message

if reply.tool_calls:
    messages.append(reply.model_dump(exclude_none=True))
    for call in reply.tool_calls:
        city = json.loads(call.function.arguments)["city"]  # written by a model: check it
        messages.append({"role": "tool", "tool_call_id": call.id, "content": f"31C in {city}"})
    reply = client.chat.completions.create(model="relay/auto", messages=messages, tools=tools).choices[0].message
print(reply.content)
```

## Structured output

```python
schema = {"type": "object", "properties": {"city": {"type": "string"}},
          "required": ["city"], "additionalProperties": False}
answer = client.chat.completions.create(
    model="relay/auto",
    messages=[{"role": "user", "content": "Where is the Eiffel Tower?"}],
    response_format={"type": "json_schema", "json_schema": {"name": "place", "schema": schema}},
)
print(json.loads(answer.choices[0].message.content))
```

## Embeddings

The key needs the `embeddings` scope.

```python
result = client.embeddings.create(model="openai-sim/sim-embed", input=["first", "second"])
print(len(result.data), len(result.data[0].embedding))
```

## Relay SDK and routing options

The [Python SDK](../packages/python-sdk) exposes what Relay adds, such as the routing strategy and
which provider answered. Over plain HTTP, send `"relay": {"strategy": "lowest_cost"}` in the body.
For a model name of your own with fallbacks, create a policy on the Routing page and use its alias.

## What is not supported

Relay implements chat completions, the stateless part of the Responses API, embeddings and model listing, with PNG and
JPEG images as input. It does not implement audio, files, image generation, assistants, stored responses or batches. The accepted fields and the error codes are
in the [API reference](api-reference.md).
