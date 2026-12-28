# 13. The Python engine in 0.4.0

**Status:** accepted for 0.4.0. Follows up [12](0012-python-engine.md).

**Context.** 12 asked for a new decision before the next minor release. It named the conditions for removal:
30 days on the Rust gateway without a rollback, OpenAI and Anthropic verified live, and ledger and budgets
reconciled over that time. On 2026-12-28 none of them is met: 0.3.0 is not published and no hosted provider has
been tested live. 0.4.0 adds the Responses API and image input, which are large.

**Decision.** The engine stays, frozen. It gets neither feature.

- `POST /v1/responses` and requests with images are answered with `501 engine_unsupported`, which names the
  setting to change. The key is still checked first. Nothing is dropped or translated in silence.
- The dashboard API is Python in either mode, so models can be configured for these features at any time.
  Playground and preview refuse them while the Python engine serves.
- The engine never uses a deployment's Responses API. A model whose tools work only there has no tools.

**What a rollback does to a team that uses both.** Text on Chat Completions keeps working on deployments the engine
serves. In a policy that mixes providers, the others are left out with `engine_unsupported`. Clients of the
Responses endpoint fail until they are changed or the engine is switched back. No data is lost by switching.

**Consequences.** Field-by-field comparison of the engines covers what both have. The Rust gateway's new features
are tested on their own, through the public endpoint. The conditions for removal are unchanged.
