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

## Relay SDK and routing options

The [Python SDK](../packages/python-sdk) exposes what Relay adds, such as the routing strategy and
which provider answered. Over plain HTTP, send `"relay": {"strategy": "lowest_cost"}` in the body.
For a model name of your own with fallbacks, create a policy on the Routing page and use its alias.

## What is not supported

Relay implements chat completions and model listing. It does not implement embeddings, images,
audio, files, assistants, the Responses API or batches. The accepted fields and the error codes are
in the [API reference](api-reference.md).
