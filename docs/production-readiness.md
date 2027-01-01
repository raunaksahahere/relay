# Production readiness

State on 2027-01-01: version 0.6.0 is `master`, merged as `7619d72` ([pull request 8](https://github.com/raunaksahahere/relay/pull/8)). It is not tagged and not released.
A maintenance pass on top of it, with the same version number, is [pull request 9](https://github.com/raunaksahahere/relay/pull/9).
**Relay has not run in production.** It has been built and tested on one laptop with Docker Compose, and in CI.
Nobody other than its author has reviewed the code.

VERIFIED: exercised here, with a test or a recorded check. PARTIAL: some of it. UNVERIFIED: written
but not exercised. BLOCKED: needs something not available.

VERIFIED says that something was exercised, not against what. Three kinds of evidence differ in what they show:

| Kind | What it runs against | What it covers | What it does not show |
| --- | --- | --- | --- |
| Automated tests | real PostgreSQL and Redis, providers that Relay simulates, a browser | Relay's own behaviour; repeated by CI on every push | how any vendor behaves |
| Fixture tests | replayed messages in each vendor's documented format | that the adapters read and write that format | that the vendor's service still matches it |
| Live verification | a running model server, by hand on one machine, not in CI | Ollama with `qwen3:4b`, `qwen3-vl:2b` and `nomic-embed-text` only | any hosted provider, vLLM or LM Studio |

| Area | State | Evidence, or what is missing |
| --- | --- | --- |
| `/v1` on the Rust gateway: auth, routing, failover, streaming, limits, budgets | VERIFIED | backend suite against real PostgreSQL and Redis, with simulated providers |
| Tools, structured output, embeddings | PARTIAL | suite, vendor fixtures and load tests; not run against a hosted provider |
| Responses API | PARTIAL | suite, OpenAI's documented events as fixtures, both official OpenAI clients against a running stack, translated to a live Ollama; never against OpenAI |
| Messages API | PARTIAL | suite, Anthropic's documented events as fixtures, the official Anthropic library; never against Anthropic |
| Coding agents through `relay launch` | PARTIAL | Claude Code, Codex, OpenCode and pi as released, against **simulated models** only ([what was run](guides/coding-agents.md#what-is-tested)) |
| Prompt templates, splits, experiments | VERIFIED | suite and browser tests, with simulated models |
| Guardrails | VERIFIED as written | deterministic tests. They find patterns and miss what does not look like one ([known errors](guides/guardrails.md)) |
| Policy files, project and end-user budgets, keys for one task | VERIFIED | suite, with parallel requests, and browser tests |
| Tools and web search | PARTIAL | a local server made with the official MCP library, a simulated SearXNG; no third party's server |
| Costs, forecast, unusual days, recommendations | VERIFIED as arithmetic | suite against the ledger. Forecasts are withheld when the past supports none; their errors are known for [made-up histories](guides/costs.md#forecast) only |
| Simulations | VERIFIED as a replay | suite: decides as the gateway did, and leaves Redis and all other tables unchanged. Its costs are estimates |
| Semantic cache (**experimental**) | PARTIAL | suite with two gateways, and one real embedding model on [411 frozen pairs of questions](guides/semantic-cache.md#how-often-it-is-wrong): 0 of 250 wrong, but also 0 of 161 paraphrases found. One model, labels reviewed by no person, never on real traffic. Zero wrong matches there is no proof of safety: observe before serving. Removals hold for requests in flight ([guarantee and limits](guides/semantic-cache.md#what-a-removal-guarantees)) |
| Text from PDF files | PARTIAL | generated files, broken and encrypted ones, and files that unpack to 500 MB; no collection of real documents |
| Running code | BLOCKED | not offered: no isolated sandbox was available to verify |
| Azure OpenAI, Amazon Bedrock | BLOCKED | no accounts; tested against the documented format only |
| The `relay` command | PARTIAL | Linux, with a simulated credential store; not on macOS |
| Image input | PARTIAL | suite, each provider's documented format, two gateways on one budget; one local model, `qwen3-vl:2b`, [saw the images](releases/v0.4.0.md#live-ollama); never against a hosted provider |
| Ollama | VERIFIED for text and images | `qwen3:4b`: chat and Responses, streaming, tools, JSON schema. `qwen3-vl:2b`: PNG and JPEG on both endpoints. `nomic-embed-text`: embeddings, their charges, limits and budgets |
| Hosted providers: OpenAI, Anthropic, Gemini, Groq, Mistral, DeepSeek, Together, OpenRouter | BLOCKED | no keys; tested against wire-format fixtures only ([table](provider-capabilities.md)) |
| vLLM, LM Studio | UNVERIFIED | fixtures only; no server was available |
| OpenAI-compatible endpoints | PARTIAL | Relay's simulated model server, through the dashboard and the official OpenAI clients |
| Model lists, imports, prices, diagnostics, Compare | VERIFIED | suite and browser tests, with simulated servers |
| Dashboard | VERIFIED | 43 browser tests; axe (WCAG 2.2 AA rules) checks |
| Screen readers, browsers other than Chromium | UNVERIFIED | |
| Clean copy to running demo | VERIFIED | separate Compose project, with image layers cached on this machine |
| `/v1` with the Python API and worker stopped | VERIFIED | checked on a running stack, chat and Responses, streamed and not |
| Two gateway replicas behind the edge | VERIFIED | checked before 0.2.0; shared limits and budgets are covered by the suite |
| Replacing containers behind the edge | VERIFIED | [measured](performance.md#replacing-containers) and repeated in CI. New requests get 503 while a single gateway is replaced |
| Memory with large images | VERIFIED | [measured](performance.md#images-memory-and-limits) at the limits, on both endpoints |
| Upgrade from the previous version, restore, downgrade | VERIFIED | [rehearsal](releases/v0.6.0.md#upgrade-and-rollback) on an isolated stack; restore again on 2027-01-01, with a good and a truncated dump |
| Tenant isolation, permissions | VERIFIED | tests walk every route; no external penetration test |
| Dependency advisories | VERIFIED | pip-audit, npm audit and cargo audit run in CI. For 0.5.0 all three passed in CI. At 0.4.0 it knew no vulnerability; `chrono` is flagged unmaintained (RUSTSEC-2026-0543), without a fixed version |
| CI | VERIFIED for `master` at `7619d72` | [all eight jobs passed](https://github.com/raunaksahahere/relay/actions/runs/53128135290) |
| Independent code review | UNVERIFIED | none has taken place |
| Performance | PARTIAL | one laptop, simulated providers ([performance](performance.md)) |
| Alerting | PARTIAL | rules exist; no Alertmanager, so nothing is delivered |
| TLS, public deployment, high availability of PostgreSQL and Redis | UNVERIFIED | not provided by this repository; Redis Cluster is not supported |
| Long-running soak, large data volumes | UNVERIFIED | query plans checked at 300,000 requests; simulations and cost reports [timed](performance.md#larger-histories) at 500,000, where the cost report takes 24 seconds. It is stopped after 60; making it faster is planned for v0.7.0 |

## Ready for

Development, demonstration and self-hosted use by a small trusted team on one machine, with a local
model or with provider keys and low budgets while the hosted adapters are unproven.

## Before serving strangers or money that matters

1. Verify each hosted provider you use live: chat, a stream, a tool call, an image if you use them, and the cost against its invoice.
2. Put TLS in front; set `RELAY_ENVIRONMENT=production`; disable registration.
3. Scheduled backups off the host, and a rehearsed restore.
4. Alert delivery.
5. A soak test at your own load.
