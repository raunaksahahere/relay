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

Each released client below was started with `relay launch` on 2026-12-29, in a throwaway home folder, against a local Relay whose models are
**simulated**. No paid model and no account of its maker was used.

| Agent | Settings, with a stand-in program | Real client, simulated model | Real client, tool round trip |
| --- | --- | --- | --- |
| Claude Code 2.1.358 | Yes | Yes, on an Anthropic-style and an OpenAI-style model | Yes, on the OpenAI-style model, with a failed command |
| Codex 0.179.0 | Yes | Yes | Yes |
| OpenCode 1.18.34 | Yes | Yes | Yes |
| pi 1.12.0 | Yes | Yes | **Not tested** |

The simulator answers in fixed text and calls the first tool it is offered, so this shows that the protocols fit, **not** that an agent does
useful work. **No agent has been run through Relay against a real model.** Older and newer releases may send something Relay refuses.

What `relay launch` turns off so that requests are accepted:

- **Claude Code, on a model that is not reached through Anthropic's API:** effort and thinking. It first sends one or two requests with system
  messages inside the conversation, which Relay refuses; Claude Code then sends the text another way. Those refusals show in the session.
- **Codex:** reasoning summaries, multi-agent tools, goals, questions to the user and web search. Relay's Responses API takes `function` tools only,
  so an MCP server that Codex presents as a group of tools is refused.
- **pi:** the `store` field.

## What the agent is given

The key is in the environment of the agent, and in no argument or file. Commands that the agent runs can read that environment.
Unless you turned it off when signing in, the agent therefore gets [a key of its own](keys-and-ceilings.md#keys-for-one-task): for the
chosen model only, within the budgets of your sign-in, and revoked when the agent ends. If `relay` itself is killed it ends a day later.

| Agent | API | Settings |
| --- | --- | --- |
| Claude Code | [Messages](messages-api.md) | Environment variables. Its own profile in `~/.config/relay/agents/claude`, because settings in `~/.claude` would win over them. Your claude.ai sign-in, plugins and history stay out of it |
| Codex | [Responses](responses-api.md) | `-c` options over your configuration, for this run. Automatic retries are off, and so is what is listed above |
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
