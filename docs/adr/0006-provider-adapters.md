# 6. Own adapters over HTTP

**Status:** accepted

**Context.** Providers differ in parameters, streaming format, usage reports and errors. Retry and
billing decisions depend on exact error semantics.

**Decision.** One small adapter per provider on HTTPX. Each maps failures to one error type with a
class and `may_have_executed`.

**Alternatives.** Vendor SDKs retry on their own, which would hide attempts from budgets and
breakers. A library that covers many providers would make those semantics someone else's.

**Consequences.** Every byte sent is visible and tested against recorded contracts. New providers
need an adapter of about a hundred lines, and API changes must be followed by hand. OpenAI and
Anthropic adapters are tested against fixtures only; Ollama also against a live server.

**Update, 0.3.0.** Adapters are now per wire protocol, and providers that share one differ by data in
`presets.json`: see [provider adapters](../architecture/provider-adapters.md). The decision against
vendor SDKs stands.
