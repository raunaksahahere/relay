# The MCP server

Assistants that speak the [Model Context Protocol](https://modelcontextprotocol.io) can ask Relay about spending, budgets, models and
requests. The server only reads, and it is off until an owner turns it on under **Settings → Team**.

- Address: `https://<relay>/mcp` (Streamable HTTP)
- Header: `Authorization: Bearer <a key with only the scope read>`

| Tool | Answers |
| --- | --- |
| `get_spend` | Requests, tokens and cost by model, for the team or this key |
| `get_budgets` | Budgets that apply, and what is left |
| `list_models` | Models with prices, and whether this key may call them |
| `list_requests`, `get_request` | How requests were routed, tried and charged |
| `get_session` | One [session](sessions.md) in order |

Prompts, answers, provider error texts, credentials, members and other keys are never part of an answer. Names that callers gave to models,
sessions and projects are; an assistant should treat them as data. Together with `/api/client`, a key can make 120 calls a minute.

Supported revisions: `2026-07-28`, and the handshake of `2025-11-25`, `2025-06-18` and `2025-03-26`. Tested with the official Python client in both
forms, not with any particular assistant.
