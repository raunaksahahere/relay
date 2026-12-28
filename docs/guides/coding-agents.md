# Coding agents through Relay

`relay launch` starts Claude Code, Codex, OpenCode or pi so that its requests go through Relay: routed, limited by a
budget, and recorded. The settings end with the process. **The agent's own configuration is never written.**

```bash
relay login                                   # once. Choose models, a daily limit and an expiry in the browser
relay launch claude --model anthropic/claude-sonnet-5-6 --preview     # shows the settings, changes nothing
relay launch claude --model anthropic/claude-sonnet-5-6
relay launch codex -- exec "explain this repository"                  # what follows -- goes to the agent
relay logout                                  # revokes the key
```

Before it starts, Relay checks that the key may send requests and has budget left, and that the agent's version fits.
Afterwards it says how many requests the session made and what they cost, with a link to
[the session](sessions.md). `--project NAME` counts it towards a project. The agent's exit code is passed on.
When the model is not free and the key has no budget, it asks first, or needs `--yes`.

## What is tested

| Agent | Configuration generated | Client handshake | Real work end to end |
| --- | --- | --- | --- |
| Claude Code 2.1.181 and later | Yes, with a simulated program | **Not tested** | **Not tested** |
| Codex 0.179 | Yes, with a simulated program | **Not tested** | **Not tested** |
| OpenCode 1.18 | Yes, with a simulated program | **Not tested** | **Not tested** |
| pi | Yes, with a simulated program | **Not tested** | **Not tested** |

No real agent has been run against Relay. The endpoints are tested with the official OpenAI and Anthropic libraries, and that
does not prove that an agent works. **Expect gaps**, above all these:

- **Codex** may send tools that are not of type `function`. Relay's Responses API refuses those, and names the tool.
- **OpenCode** reads its settings from `OPENCODE_CONFIG_CONTENT`. Version 1.18 contains it, but its documentation does not mention it.
- **pi** was not installed where this was written. Its settings follow its documentation.

## What the agent is given

The key is in the environment of the agent, and in no argument or file. Commands that the agent runs can read that environment.
Unless you turned it off when signing in, the agent therefore gets [a key of its own](keys-and-ceilings.md#keys-for-one-task): for the
chosen model only, within the budgets of your sign-in, and revoked when the agent ends. If `relay` itself is killed it ends a day later.

| Agent | API | Settings |
| --- | --- | --- |
| Claude Code | [Messages](messages-api.md) | Environment variables. Its own profile in `~/.config/relay/agents/claude`, because settings in `~/.claude` would win over them. Your claude.ai sign-in, plugins and history stay out of it |
| Codex | [Responses](responses-api.md) | `-c` options over your configuration, for this run. Web search and automatic retries are off |
| OpenCode | Chat Completions | `OPENCODE_CONFIG_CONTENT`, with Relay as the only provider |
| pi | Chat Completions | `models.json` in its own folder, `~/.config/relay/agents/pi` |

Organisation-wide (managed) settings, and settings of the project you work in, can still override these. In Claude Code, `/status`
shows the address in use.

## Choosing a model

- Name one model for longer work. With an alias, each request is routed on its own; a change of model loses the provider's
  prompt cache, and requests with thinking go only to Anthropic models.
- Claude Code with models that are not Claude: Anthropic does not support it. Relay translates what it can and refuses the rest.
- Agents resend the whole conversation each time. On Anthropic models cached input costs far less, and Relay charges it at its own price.

## Limits to raise

| Setting | Default | Why |
| --- | --- | --- |
| `RELAY_MAX_BODY_BYTES` | 1,000,000 | A long conversation can be larger. The answer is then `413 request_too_large` |
| `RELAY_MAX_OUTPUT_TOKENS` | 16,384 | Relay tells the agents this limit. More is refused |
| Requests and tokens per minute | per key and team | Agents send bursts |

## By hand

`--preview` prints everything needed to configure an agent yourself. For a client that is not listed: `https://<relay>/v1` for
OpenAI-style clients, `https://<relay>` for Anthropic-style ones, and a Relay key where the provider's key would go.

OpenCode 2 has another format, which `relay launch` does not write:

```jsonc
// opencode.jsonc
{
  "providers": {
    "relay": {
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": { "baseURL": "https://relay.example/v1", "apiKey": "{env:RELAY_API_KEY}" },
      "models": { "relay/auto": {} }
    }
  }
}
```

## When something fails

| Message | Meaning |
| --- | --- |
| `… is not installed` | There is no such program on the `PATH` |
| `this Claude Code cannot be used` | The version is too old; the message has the command to update |
| `no_compatible_model` | No model behind the alias can do what the agent asked. The answer names what each lacks |
| `X: Extra inputs are not permitted` | The agent uses a feature Relay does not carry. Claude Code turns several of them off by itself after this answer |
