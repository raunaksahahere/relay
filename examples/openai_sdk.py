"""The official OpenAI SDK against Relay. Only base_url and the key change.

Needs RELAY_API_KEY, and RELAY_BASE_URL if Relay is not on localhost:8000.
"""

import os

from openai import OpenAI

base = os.environ.get("RELAY_BASE_URL", "http://localhost:8000")
client = OpenAI(base_url=f"{base}/v1", api_key=os.environ["RELAY_API_KEY"])
messages = [{"role": "user", "content": "Name one use of a token bucket."}]

raw = client.chat.completions.with_raw_response.create(
    model="relay/auto", messages=messages, max_tokens=100
)
print(raw.parse().choices[0].message.content)
print("Answered by", raw.headers["x-relay-provider"], "request", raw.headers["x-relay-request-id"])

stream = client.chat.completions.create(
    model="relay/auto",
    messages=messages,
    max_tokens=100,
    stream=True,
    stream_options={"include_usage": True},
    extra_body={"relay": {"strategy": "lowest_latency"}},  # Relay's own options
)
for chunk in stream:
    if chunk.choices:
        print(chunk.choices[0].delta.content or "", end="", flush=True)
    if chunk.usage:
        print(f"\n{chunk.usage.total_tokens} tokens")
