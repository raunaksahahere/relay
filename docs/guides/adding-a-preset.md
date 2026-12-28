# Adding a provider preset

For contributors. If a provider speaks OpenAI's format, it needs data and tests, but no code. Teams that only want to *use* such a provider take
[the OpenAI-compatible preset](custom-endpoints.md) instead.

## 1. Read, and write down only what is there

Collect from the provider's own documentation: the base URL, the header for the key, the name of the token limit, whether a stream reports usage, whether
JSON schemas work with streams and with tools, the format of the model list, and models with limits and prices. **Leave out what you cannot find.**
Unknown means refused, which is better than a wrong promise. A name and a logo are not a preset.

## 2. Draft it

```json
{
  "id": "example", "name": "Example AI", "category": "hosted", "protocol": "openai",
  "base_url": "https://api.example.com/v1", "auth": ["bearer"],
  "profile": {"token_limit": "max_tokens", "stream_usage": true},
  "discovery": {"format": "openai", "path": "/models"},
  "docs": "https://example.com/docs", "key_url": "https://example.com/keys",
  "setup": "Create an API key in the console.", "limitations": ["No embeddings."],
  "source": "https://example.com/docs/models", "models": []
}
```

If every customer has an address of their own, use `endpoints` instead of `base_url`, with `*` for the one label that differs:
`["https://*.example.com/v1"]`. Keys are then only sent to addresses of that shape. Fields left out of `profile` have the most careful value;
all of them are in `Profile` in `apps/api/app/providers/presets.py`.

```bash
cd apps/api
uv run python -m app.providers.validate draft.json
```

## 3. Add it

1. Move the entry into `apps/api/app/presets.json`. Python reads it, and Rust compiles it in.
2. Add the host to the default list in `apps/api/app/core/config.py` **and** `apps/gateway/src/config.rs`.
3. Add a row to `CASES` in `apps/api/tests/contract/test_presets.py`. The same tests then run for your provider: requests, streams, broken streams, tools,
   schemas and errors.
4. Write `docs/providers/<id>.md` and a row in [provider capabilities](../provider-capabilities.md). Say **Fixture tested**, not live.

`make check-presets` says what is missing. `make test-gateway` runs the contract.

## 4. Live evidence

A fixture shows that Relay follows the documentation. Only a real call shows that the provider does. If you have an account, add one test request
per row of the capability table, and write the date, the model and the result into the provider's page. Never put a key, or a real person's text, into a fixture.

A provider with a format of its own needs an adapter: [provider adapters](../architecture/provider-adapters.md#adding-a-protocol).
