# Custom endpoints

Any server with OpenAI's `/chat/completions` format can be a provider. Because Relay calls the
address from inside your network, the **operator** decides which addresses are possible, in `.env`.
Team administrators choose among them.

| Setting in `.env` | Allows |
| --- | --- |
| `RELAY_PROVIDER_HOST_ALLOWLIST` | These hosts over HTTPS. Contains the known providers, and Ollama's and Docker's local names |
| `RELAY_PROVIDER_LOCAL_HOSTS` | Your own servers, as `host` or `host:port`. Plain HTTP and no key are fine |
| `RELAY_CUSTOM_ENDPOINTS=public` | Also any named HTTPS endpoint on port 443 of the public internet |

Run `make up` after a change. If your `.env` already sets the allowlist, add the new providers'
hosts to it: [upgrading](../upgrading.md#to-030).

Always refused: link-local addresses (such as cloud metadata at 169.254.169.254), credentials in
the URL, and redirects. With `public`, names that lead to private addresses are refused when the
connection is made, so changing DNS afterwards does not help an attacker.

## Try it without a key or a GPU

A simulated model server is included. Its answers are made by rule, not by a model.

```bash
docker compose -f docker-compose.yml -f docker-compose.models.yml up -d --wait
```

In Relay: **Add provider → OpenAI-compatible endpoint**, base URL `http://model-server:9000/v1`, key
`simulated-key`. Then, with a Relay API key:

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $RELAY_API_KEY" -H "Content-Type: application/json" \
  -d '{"model": "<deployment ID>/demo-chat", "messages": [{"role": "user", "content": "Hello"}]}'
```

`demo-broken` always fails and `demo-limited` is always rate limited, so a policy of `demo-broken`
and then `demo-chat` shows fallback.

## vLLM on another machine

```bash
# on gpu-box
vllm serve Qwen/Qwen3.5-9B --host 0.0.0.0 --api-key "$VLLM_KEY"
# on the Relay machine, in .env, then: make up
RELAY_PROVIDER_LOCAL_HOSTS=gpu-box:8000
```

**Add provider → vLLM**, base URL `http://gpu-box:8000/v1`. More in [vLLM](../providers/vllm.md).

## LM Studio on the same machine

```bash
lms server start --bind 0.0.0.0
```

**Add provider → LM Studio** and keep `http://host.docker.internal:1234/v1`. More in
[LM Studio](../providers/lm-studio.md).

## When an endpoint differs

Relay assumes plain chat, and sends only what you say the server accepts.

1. State what each model can do under **Models → Edit**: tools, JSON schema, embeddings.
2. Under **Configuration → Compatibility**, change what the server names differently.

| Setting | When to change it |
| --- | --- |
| Version path | The server has no `/v1` |
| Output limit is sent as | The server refuses `max_tokens` |
| Reports usage in streams | On if it understands `stream_options.include_usage`. Without it, streamed usage is estimated |
| Accepts strict tool schemas, accepts parallel_tool_calls | On if it does |
| JSON schema works with streaming, with tools | Off if it cannot combine them |
| Forced tool choice is sent as | The word is `any`, not `required` |
| Embedding size is sent as | The field is `output_dimension` |

A difference this cannot express needs a [preset or an adapter](../architecture/provider-adapters.md).
