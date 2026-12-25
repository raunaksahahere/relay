# Examples

Start the demo (`make demo`), create a key under **API keys**, then:

```bash
export RELAY_API_KEY=relay_sk_...
cd packages/python-sdk
uv run python ../../examples/chat.py          # Relay's client: answer, cost, streaming
uv run python ../../examples/async_fanout.py  # 20 parallel requests
uv run python ../../examples/openai_sdk.py    # the official OpenAI SDK, unchanged
```
