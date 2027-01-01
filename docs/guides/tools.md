# Tools, web search and documents

Relay can pass calls on to tools that you approved, and read the text out of PDF files. All of it is optional and off by default, and the quickstart needs none of it.

It takes three decisions by three people before anything is called:

1. The **operator** lists servers in the configuration. Nobody can add an address in the dashboard or in a request.
2. An **owner or admin** grants single tools to the team, with calls per day, under **Control > Tools**.
3. A **key** needs the scope `tools`. No key has it unless you ask for it.

A model never starts a tool. When a model answers with a tool call, your application decides whether to make it, here or anywhere else.

## Approving servers

`RELAY_TOOL_SERVERS` in `.env` is a JSON list. Restart with `make up` after a change.

```sh
RELAY_TOOL_SERVERS='[{"id":"notes","kind":"mcp","url":"http://notes:8000/mcp","token":"..."},{"id":"web","kind":"searxng","url":"http://searxng:8080"}]'
```

| Field | Meaning |
| --- | --- |
| `id` | Short name, used in addresses |
| `kind` | `mcp`: a server with MCP's Streamable HTTP transport. `searxng`: a SearXNG instance with the JSON format turned on |
| `url` | Only this address is called. Redirects are not followed |
| `token` | Optional, sent as a bearer token. It is never shown |
| `name`, `timeout_ms` | Shown in the dashboard; time for one call, 20 seconds unless you say otherwise, at most 120 |

The API container has to be able to reach the server. Relay does not start one and ships none.

## Granting tools

**Show tools** asks the server what it offers. Read the description before you grant a tool: it is the server's own claim, and Relay cannot check what the tool does.

The grant holds for the definition you saw. Relay compares it before every call. If a server later changes the description or the arguments, calls are refused with
`409 tool_changed` until an administrator has reviewed the tool.

## Calling

```sh
curl http://localhost:8000/api/client/tools -H "Authorization: Bearer $RELAY_API_KEY"

curl http://localhost:8000/api/client/tools/web/web_search -H "Authorization: Bearer $RELAY_API_KEY" \
  -H "Content-Type: application/json" -d '{"arguments": {"query": "postgres 18 release notes", "limit": 5}}'
```

The first lists the granted tools with their JSON schemas, which you can hand to a model. The second makes one call:

```json
{"id": "...", "content": [{"type": "text", "text": "..."}], "is_error": false, "notice": "Data from outside. ..."}
```

- **Treat the result as text from a stranger.** It may contain instructions meant for your model. [Guardrails](guardrails.md) see it only when you send it to a model.
- A call is made once and never repeated, because it may have had an effect.
- Only text comes back. Pictures, sound and resource links are named as `omitted`.
- Arguments may have 64 kB and results 1 MB. A key can make 120 calls a minute, together with the other calls to `/api/client`.
- `web_search` returns titles, addresses and excerpts. It does not open pages, and Relay has no way to fetch an address from a request.

## Documents

With `RELAY_DOCUMENTS_ENABLED=true` a server called **Documents** appears, whose only tool `extract_text` is granted like any other. Send the file itself:

```sh
curl http://localhost:8000/api/client/documents -H "Authorization: Bearer $RELAY_API_KEY" \
  -H "Content-Type: application/pdf" --data-binary @report.pdf
```

The answer has the text by page, `page_count`, `unreadable_pages` and `truncated`.

| Limit | |
| --- | --- |
| Types | PDF, and UTF-8 text as `text/plain`, `text/markdown` or `text/csv` |
| Size | 10 MB, the first 200 pages, the first million characters |
| Resources | 384 MB, 10 seconds of processor time and 20 seconds in all, two documents at a time per API process |
| Kept | Nothing. The file and its text are gone when the answer is sent |

PDFs are read in a process of their own that starts with an empty environment. There is no text recognition: scanned pages come back empty, with a note. Tables and
columns lose their layout.

## What is recorded

Time, tool, key, size, duration and error code of each call, for as long as request logs. The page shows calls, failures and the average duration of the last 30 days.
Arguments, results and documents are not stored. Relay does not know what a server charges, so tool calls have no cost and count against no budget.

## Running code

Relay does not run code, neither for a model nor for you. That needs a sandbox which is isolated from Relay and the host, and none has been verified to work with it.
