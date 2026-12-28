# Provider adapters

Four things that used to be one are separate:

| | What it is | Where |
| --- | --- | --- |
| Protocol | A wire format: `openai`, `anthropic`, `gemini`, `ollama`, `mock` | an adapter in `apps/gateway/src/providers/` |
| Preset | A known provider: protocol, address, sign-in, differences, documented models | data in `apps/api/app/presets.json` |
| Deployment | A team's connection | a row in `providers` |
| Model | What a deployment serves, with capabilities, their sources and prices | rows in `models`, `model_pricing` |

```mermaid
flowchart LR
  file[presets.json] -->|read at start| api[Python control plane<br/>checks, discovery, defaults]
  file -->|compiled in| gw[Rust gateway]
  api -->|providers, models, prices| pg[(PostgreSQL)]
  pg -->|snapshot| route[Routing<br/>who can serve this?]
  route --> dialect[Dialect<br/>protocol + profile + sign-in]
  dialect --> openai[openai.rs] & anthropic[anthropic.rs] & gemini[gemini.rs] & ollama[ollama.rs]
  openai & anthropic & gemini & ollama --> outbound[outbound.rs<br/>which addresses are allowed]
```

Nine of the twelve presets use the OpenAI adapter. Their differences are a **profile**, a small set
of typed settings: the name of the token limit, whether a stream can report usage, whether a schema
can be combined with tools, and so on. A preset with an unknown key does not load, in either
language.

## The contract

An adapter answers four calls: complete, stream, embed, and what it cannot do. It must

- send nothing the preset does not document. Routing refuses the request earlier, with a reason;
- turn every failure into a `ProviderError` with a class and an honest `may_have_executed`. That flag
  decides whether a retry is safe and whether the attempt is charged;
- report usage, or leave it out so that it is estimated and marked;
- never put a credential in a URL, an error or a log.

`tests/contract/test_presets.py` runs the same tests for every preset, against a local server that
answers in the documented format. A test fails if a preset has no row there.

## Discovery and checks

They run in Python (`app/providers/connection.py`), because they are management, not inference. One
reader exists per list format. A reader fills in only what the provider states.

## Two upstream APIs

An OpenAI deployment can be called through Chat Completions or the Responses API (`profile.responses`, and
`supports_responses` on the model). `wire()` in `routing.rs` chooses per candidate, before anything is sent: a request that came in as
Chat Completions stays there unless only the other API can serve it. The choice is part of the routing decision and
of the attempt record.

Everything between the endpoint and the adapter uses one request type and one stream of events. `responses.rs` turns a
Responses request into it, `pipeline/responses.rs` writes the answer, `providers/responses.rs` is the adapter for the upstream side.

Images pass through as checked bytes with a type and size. Each adapter writes its own format. `profile.image_parts` says
whether an OpenAI-compatible endpoint takes them; the vision capability and the cost rule belong to the model.

## Adding a preset

For a provider with OpenAI's format:

1. Add an entry to `presets.json`: address, sign-in, profile, list format, documented models with
   prices, limitations. Leave out what the documentation does not say.
2. Add its host to the allowlist default in `app/core/config.py`, `src/config.rs`,
   `docker-compose.yml` and `.env.example`.
3. Add a row to `CASES` in `test_presets.py`.
4. Write `docs/providers/<id>.md` and a row in [provider capabilities](../provider-capabilities.md).

`make test` covers the rest. The dashboard shows the preset without a change.

## Adding a protocol

Add a variant to `Protocol` in `preset.rs`. The compiler then lists every operation that has to
decide what to do with it. Write the adapter, add the kind to the `kind_valid` constraint in a
migration, and to `Protocol` in `presets.py`.

## The Python engine

It is kept for going back to 0.2.0 workloads and speaks only what 0.2.0 did. Deployments with a newer
preset or changed compatibility settings are not eligible on it, with the reason
`engine_unsupported`.

## Limits of this design

- Presets are part of a release. A team cannot define one; it uses the OpenAI-compatible preset.
- A provider that changes its format needs a new release.
- Metrics carry the deployment ID as a label. The gateway keeps the first 500 names and counts the
  rest as `other`.
