# Data and privacy

**Stateless is not the same as storing nothing.** Relay keeps no conversation: no prompt, answer or image, unless an owner turns content logging on, and then
only text. It does keep a record of every request, for accounting, limits and operation: who called when, which model, how many tokens and images, what
it cost, how it was routed and which error occurred. The table lists all of it.

## What is stored

| Data | Where | Kept |
| --- | --- | --- |
| Prompts and answers | **Not stored** unless an owner turns content logging on | the team's log retention |
| Images in requests | **Never stored**, also not with content logging on, which keeps `[image/png 640x480]` | memory, until the request ends |
| Reasoning a provider returns | **Not stored**. Encrypted items are passed to the client | |
| Cached answers, when the team turns the cache on. Never for the Responses API or requests with images | Redis | the cache TTL, at most 7 days |
| Answers for similar questions, when a team turns the [semantic cache](guides/semantic-cache.md) on and a request asks for it: the answer, an embedding of the question, IDs. **Not** the question, but an answer can quote it, and an embedding can partly be turned back into text | Redis | its TTL, at most 24 hours |
| Request metadata: endpoint, number, size and type of images, model, tokens, cost, timings, error codes, routing | PostgreSQL | log retention, 1 to 365 days, default 30 |
| Names a caller gives to a session and a project | PostgreSQL, as sent, so put nothing personal in them | log retention |
| End users a caller names | PostgreSQL, as a keyed digest that differs between teams | log retention |
| Usage imported from other tools: time, model, tokens, cost, file name | PostgreSQL | until removed |
| Prompt templates and their versions | PostgreSQL | until deleted by an operator |
| What a guardrail found: the rule, the outcome and a count, never the text | PostgreSQL | log retention |
| Simulations: the policy tried, results in numbers, and which requests were compared. No content | PostgreSQL | 7 days by default, at most 30 |
| Calls of tools: time, tool, key, size, duration, error code. **Not** arguments, results or documents | PostgreSQL | log retention |
| Values put into a template | Like the rest of a prompt: **not stored** unless content logging is on | |
| Cases of an experiment, and its answers if you choose to keep them | PostgreSQL, readable for developers and above | 1 to 30 days as chosen, default 7. Numbers and ratings stay |
| Usage ledger: tokens, cost and project per attempt | PostgreSQL | not deleted by retention. The end user's digest is cleared with the log retention, after 32 days at the earliest, because monthly budgets need it |
| Counters for limits, health and statistics per provider, recent events for the dashboard, sign-in attempts per address | Redis | short-lived, or bounded in number |
| Service logs (addresses, paths, status, request IDs), metrics, and traces if switched on | where you send them | as configured there |
| Accounts, teams, audit log | PostgreSQL | until deleted by an operator |
| Provider credentials | PostgreSQL, encrypted | until replaced or removed |
| API keys and session tokens | PostgreSQL, as keyed digests only | until revoked or expired |

With content logging on, only owners and admins can read the stored text.

## What leaves your network

A prompt goes to the provider that serves it. A `local_only` team or policy excludes remote
providers, and fallback cannot override it. With the semantic cache, eligible questions also go to the embedding model you chose. Traces and metrics go to the collector you configure
and carry no prompt or answer text. Relay sends no telemetry anywhere else.

Relay never downloads an address found in a request. Image files are passed on unchanged, including metadata such as
the place a photo was taken.

**What a provider keeps is up to the provider.** Relay asks OpenAI's Responses API not to store answers (`store: false`), but that is
not zero retention: OpenAI documents abuse-monitoring logs of up to 30 days (read on 2026-12-28).

## Backups

A database dump contains everything in the PostgreSQL rows above. Protect it like the database.
