# Data and privacy

## What is stored

| Data | Where | Kept |
| --- | --- | --- |
| Prompts and answers | **Not stored** unless an owner turns content logging on | the team's log retention |
| Cached answers, when the team turns the cache on | Redis | the cache TTL, at most 7 days |
| Request metadata: model, tokens, cost, timings, error codes, routing | PostgreSQL | log retention, 1 to 365 days, default 30 |
| Usage ledger: tokens and cost per attempt | PostgreSQL | not deleted by retention |
| Accounts, teams, audit log | PostgreSQL | until deleted by an operator |
| Provider credentials | PostgreSQL, encrypted | until replaced or removed |
| API keys and session tokens | PostgreSQL, as keyed digests only | until revoked or expired |

With content logging on, only owners and admins can read the stored text.

## What leaves your network

A prompt goes to the provider that serves it. A `local_only` team or policy excludes remote
providers, and fallback cannot override it. Traces and metrics go to the collector you configure
and carry no prompt or answer text. Relay sends no telemetry anywhere else.

## Backups

A database dump contains everything in the PostgreSQL rows above. Protect it like the database.
