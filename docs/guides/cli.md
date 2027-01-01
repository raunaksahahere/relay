# The `relay` command

Sets up and runs an installation, and uses one from a terminal. It is a small Rust program in
[`apps/cli`](../../apps/cli). No binaries are published: `./relay` in the checkout builds it the first
time, with cargo if you have it and otherwise inside Docker. On macOS without Rust, use `make demo`.

## From a checkout to a request

```bash
./relay up --demo     # creates .env, builds, starts, waits until everything is healthy
./relay login         # opens the dashboard, where you approve the sign-in
./relay test          # one small request, and what Relay recorded about it
```

`up` can be repeated, and continues after an interruption with the same secrets and data. Without `--demo`,
create an account in the dashboard; **Get started** then leads to a first request with simulated models, a
local model or your own provider account.

| Command | |
| --- | --- |
| `relay init` | Only create `.env`. An existing one keeps every value; settings that a newer version needs are added |
| `relay up` | `--demo`, `--observability` / `--no-observability`, `--web-port`, `--api-port`, `--no-build` |
| `relay status` | What is running. Fails when something that should be ready is not |
| `relay doctor` | Checks and what to do. `--report` adds recent logs of unhealthy services with secrets removed |
| `relay down` | Stop. Data is always kept: this program has no option that removes it |
| `relay login` / `logout` / `whoami` | See below |
| `relay providers` / `models` / `usage` | What the team has, what this key can call, and what was spent |
| `relay costs --by model --range 30d` | [Spending](costs.md) by model, provider, project and more |
| `relay forecast` | Month end, when budgets are reached, unusual days; or why past spending supports [no forecast](costs.md#forecast) |
| `relay cache --days 30` | What the [semantic cache](semantic-cache.md) (experimental) found, saved and cost |
| `relay simulate start\|list\|status\|results\|cancel` | [Try a policy](simulations.md) on past requests. Starting and cancelling need a key with the scope `simulate`. `--output-change 20` adds the cost if other models wrote 20% less or more |
| `relay test` | One request of at most 32 output tokens. Asks first, or needs `--yes`, when the model is not free |
| `relay sessions [id]` | Sessions, or [one of them](sessions.md) in order |
| `relay request <id>` | How one request was routed, tried and charged, with a link to the dashboard |
| `relay import-usage <file> --source <name>` | Add [another tool's usage](imported-usage.md). `--dry-run` only checks |
| `relay launch <agent>` | Start Claude Code, Codex, OpenCode or pi [through Relay](coding-agents.md). `--preview` only shows how |

A new installation runs the core only. Prometheus, Grafana and Jaeger need about 1.4 GB more memory at their
limits; `--observability` adds them. `make demo` still starts everything.

## Signing in

`relay login` shows a code and opens a page of the dashboard. There you check the code and choose what the key
may do, when it expires (at most 90 days) and an optional daily limit. The terminal then collects the key, once.
The request expires after ten minutes. Until it is collected there is no key anywhere, only the permission to make one.

The key is kept in the system's credential store: the Secret Service (`secret-tool`) on Linux, the keychain on macOS.
Where neither answers it goes to `~/.config/relay/logins.json`, which only you can read, and `login` says so.
`relay logout` revokes the key at the server. You can also revoke it in the dashboard under API keys.

For a server without a browser, or CI:

```bash
relay login --with-key < key.txt         # never as an argument, which other processes could see
RELAY_API_KEY=… relay usage --json       # nothing is stored
```

Reading providers, models and usage needs the key scope `read`. No existing key has it, and it allows neither
inference nor changes. It shows configuration and accounting: no prompts, credentials, members or other keys.

`--server` or `RELAY_URL` names another server. Plain HTTP is accepted only for this machine.

## In scripts

`--json` prints exactly one JSON document on standard output; progress goes to standard error. Errors are
`{"error": {"code", "message", "fix"}}`. Nothing waits for input when there is no terminal.

| Exit code | |
| --- | --- |
| 0 | Done |
| 1 | Failed, or a check found a problem |
| 2 | Wrong arguments |
| 3 | Something is missing: Docker, a free port, a checkout, a usable model, a coding agent or its right version |
| 4 | Not signed in, or the key lacks the permission |
| 5 | The server cannot be reached |

`relay launch` ends with the exit code of the agent once it has started.

## Tested

By the test suite: against a simulated Docker, and against a real server including the browser approval. The
keyring is tested with a simulated `secret-tool`. Not tested: a real Secret Service, and macOS as a whole.
