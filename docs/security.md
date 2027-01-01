# Security

## Trust boundaries

| Boundary | What crosses it | Control |
| --- | --- | --- |
| Client → gateway | API key, prompt | Key digest lookup on every request, strict schema, 1 MB body limit, rate limits. Bodies up to 20 MB only with images, only for a valid key and within a memory limit. Images are inline PNG or JPEG, checked without decoding whole pictures into memory; no URL is ever fetched |
| Dashboard API → gateway | User, team, operation, prompt | Private port; tokens signed with `RELAY_INTERNAL_KEY`, valid 30 seconds and bound to one body. The edge proxy refuses `/internal` and `/metrics` |
| Gateway → PostgreSQL | Configuration, accounting | A role that cannot read accounts or sessions, change configuration, issue keys or edit the ledger |
| Browser → dashboard API | Session cookie | HttpOnly, SameSite=Lax cookie; CSRF token; Origin check; role check per route |
| Tenant → tenant | Nothing should | Every query is filtered by team; non-members receive 404 |
| Gateway → provider | Prompt, provider credential | Host policy of the operator, https except for approved local hosts, credential decrypted in memory per call |
| Gateway → logs and traces | Metadata | No prompts, no keys; upstream error text is redacted and truncated |

## Role permissions

`apps/api/app/security/permissions.py` is the source; a test fails if this table differs.

| Permission | OWNER | ADMIN | DEVELOPER | VIEWER |
| --- | --- | --- | --- | --- |
| `view` | yes | yes | yes | yes |
| `use_playground` | yes | yes | yes | no |
| `manage_keys` | yes | yes | yes | no |
| `use_lab` | yes | yes | yes | no |
| `manage_alerts` | yes | yes | yes | no |
| `view_content` | yes | yes | no | no |
| `manage_config` | yes | yes | no | no |
| `manage_members` | yes | yes | no | no |
| `view_audit` | yes | yes | no | no |
| `manage_team` | yes | no | no | no |

Admins can manage developers and viewers only. A team always keeps at least one owner; owner
rows are locked while this is checked, so two owners cannot remove each other at once.

## Credentials

- **Passwords**: Argon2id. Changing a password ends every other session. Unknown emails take the
  same path and return the same message as wrong passwords.
- **Relay API keys**: 256 random bits, shown once. PostgreSQL stores an HMAC-SHA-256 digest keyed
  with `RELAY_SECRET_KEY`. A slow hash is unnecessary for a random secret and would add latency to
  every request. Revocation is read from PostgreSQL per request, so it applies at once everywhere.
- **Terminal sign-ins**: `relay login` holds a random device code, and the browser shows a short user code that
  authorises nothing by itself. Redis keeps the pending request for ten minutes under a digest of the device code. The
  key is made when the terminal collects it, once, after checking the approver's role again. Lookups are throttled.
- **The scope `read`**: lets a key read providers, models, usage and request metadata of its team through
  `/api/client`, 120 times a minute. Never content, credentials, members or other keys. A key may always revoke itself.
- **Coding agents**: `relay launch` gives the agent a key through its environment, never an argument or a file. With the scope `keys` it is a
  key for this launch and one model, revoked when the agent ends. Whatever the agent runs can read it until then.
- **The scope `keys`**: lets a key make others that can do no more than itself, last at most a day, spend from its budgets and end with it.
- **Projects and end users**: a header is a label, not a proof. A project with a budget accepts only keys made for it, and a budget per
  end user refuses requests that name none. The name of an end user is as reliable as the application that sends it.
- **The scope `tools`**: lets a key call the [tools](guides/tools.md) an administrator granted to its team, and no others.
- **The scope `import`**: lets a key add usage records measured elsewhere, which stay out of the ledger, budgets and limits.
- **The scope `simulate`**: lets a key start and stop [simulations](guides/simulations.md), which read request metadata and change nothing. `relay login` does not ask for it: a key
  that is stored on a laptop should not be able to start work on the server. Make a key for it under **API keys**.
- **End users**: `X-Relay-End-User` is stored as an HMAC-SHA-256 digest keyed with `RELAY_SECRET_KEY` and the team, never as sent.
  Rotating that key gives everybody a new name.
- **Sessions, invitations**: random tokens, stored only as digests keyed with
  `RELAY_SESSION_SECRET`, which the gateway does not have. Without it, `RELAY_SECRET_KEY` is used.
  Digests made before the split are still accepted. Invitation tokens travel in the
  URL fragment, which browsers do not send to servers, and are bound to one email.
- **Provider credentials**: encrypted with Fernet (AES-128-CBC and HMAC). Several keys can be
  configured for rotation. The API never returns them, only the last four characters. Changing a
  provider's base URL deletes its credential, so an editor cannot send a key they cannot read
  somewhere else.

## Threat model

| Threat | Mitigation | Residual risk |
| --- | --- | --- |
| Stolen API key | Model and endpoint scopes, expiry, per-key limits and budgets, rotation with grace, immediate revocation | Usable until noticed |
| Somebody is talked into approving a foreign terminal | The page names the client, shows the code to compare and says when the request came from another address; keys expire within 90 days and can have a daily limit | A user who approves anyway |
| Cross-tenant access | Team membership resolved in one dependency; a test walks every team route as an outsider | A query written without the team filter; the test covers route access, not every query |
| SSRF through a provider URL | Exact-host allowlist, addresses checked when the connection is made (so DNS cannot be changed afterwards), link-local always refused, no redirects, no userinfo or query, https unless the operator approved the host as local, 30 checks per minute and team | An operator can approve an internal host. Approved names may resolve to private addresses |
| A key sent to another host | Changing a deployment's host removes its key; keys travel only in fixed headers | An administrator can enter a key for a host they control |
| Session, project or end-user names used to reach another team | They only group requests of the team the key belongs to; every query starts from that team | A key holder can put requests into any session of its own team |
| An assistant asks for more than it should (MCP) | Off per team, needs the `read` scope, offers reads only, no content, 120 calls a minute with the other reads, browser origins checked | Whoever holds the key sees the team's spending and request metadata |
| A tool does harm, or what it returns does | Servers only from the operator's configuration, single tools granted with a daily quota, the approved definition checked before every call, no redirects, limits on time and size, results marked as untrusted, never started by a model's answer | Relay cannot know what a tool does. An application that obeys text in a result can still be misled |
| A document attacks the parser | PDFs are read in a separate process with an empty environment and limits on memory, processor time, files and time, tested with files that unpack to 500 MB | The process shares the API container's network and user |
| A value brings instructions or another variable into a template | One pass, nothing evaluated, values are never read again, types and lengths checked | A value can still try to talk the model into something, as in any prompt |
| An experiment that costs more than expected | Estimate and explicit start, a budget of its own reserved before each call, and the team's budgets | The estimate assumes full-length answers, so it is usually too high |
| The semantic cache gives an answer to the wrong question | Two opt-ins, narrow eligibility, decisive and subject words must agree, observe mode first, stop button | Similarity is no proof. Not for questions whose wrong answer does harm |
| Somebody plants an answer for others, or learns from timing or from `hit` what others asked | One key per cache by default; wider scopes only between keys with the same rights; end users always apart | In a wider scope, keys of the team can do both to each other |
| The semantic cache fills Redis, on which budgets and limits depend | A limit in bytes for all teams, after which nothing is stored | — |
| CSRF and clickjacking | SameSite=Lax, CSRF token, Origin check, `frame-ancestors 'none'` | — |
| Credential stuffing | Throttling per account and per address; fails closed if Redis is down | Distributed attempts across many accounts |
| Budget overrun by parallel requests | Maximum cost reserved in one conditional UPDATE before the call | Input is estimated; see [system design](system-design.md) |
| Prompt disclosure | Prompts are not stored unless an owner enables it; then only owners and admins can read them | Prompts still go to the chosen provider |
| Prompts leaving the network | `local_only` on a policy or team excludes every remote provider, and fallback cannot override it | — |
| CSV formula injection | Cells that start like a formula are escaped | — |
| Error detail leaking internals | Unhandled errors return a generic body; upstream text is redacted | — |
| Log flooding through rejections | At most 20 stored requests per second, per team and worker, that were refused before reaching a provider; the rest only count in metrics | A flood can keep other refusals of that second out of the log |

## Defaults to review before production

- `RELAY_ENVIRONMENT=production` refuses to start without secure cookies and a metrics token, or
  with demo mode on.
- Provider URLs may use this machine (`localhost`, `host.docker.internal`) so that a local Ollama
  works. With open registration, any account could use a health check to learn what listens there.
  Disable registration, or remove those hosts from `RELAY_PROVIDER_HOST_ALLOWLIST`.
- `RELAY_CUSTOM_ENDPOINTS=public` lets team administrators send prompts to any public HTTPS host. Keep
  `allowlist` unless they may decide that.
- Set `RELAY_REGISTRATION_ENABLED=false` for a private installation.
- Keep `RELAY_DEMO_MODE=false`. In demo mode anyone who can reach the site can sign in to the demo
  account.
- `RELAY_TRUST_FORWARDED_FOR=true` is right only behind a proxy that sets the header. The Compose
  file sets it because the web container is that proxy.
- Grafana allows anonymous read access because Compose binds it to 127.0.0.1.
- PostgreSQL and Redis are on the Compose network without TLS and are not published to the host.

## Not implemented

Redis has one user: the gateway and the dashboard API are not separated there by ACLs. Also missing:
single sign-on, multi-factor authentication, email verification, password reset by email, and
row-level security in PostgreSQL. Relay sends no email: invitation links are copied by hand.

## Reporting a vulnerability

Do not open a public issue with details. Use the repository's private vulnerability reporting.
