# Examples

Start the demo (`make demo`), create a key under **API keys**, then:

```bash
export RELAY_API_KEY=relay_sk_...
cd packages/python-sdk
uv run python ../../examples/chat.py          # Relay's client: answer, cost, streaming
uv run python ../../examples/async_fanout.py  # 20 parallel requests
uv run python ../../examples/openai_sdk.py    # the official OpenAI SDK, unchanged
uv run python ../../examples/responses.py     # the Responses API: image, tools, streaming
uv run python ../../examples/compare_deployments.py openai-sim/sim-gpt-small ollama-sim/sim-llama
```

For JavaScript, in a folder with `npm install openai`: `node openai_sdk.mjs` or
`node responses.mjs`.

To try a provider of your own without a key or a GPU, start the simulated model server and add it
as an OpenAI-compatible endpoint: see [custom endpoints](../docs/guides/custom-endpoints.md).
