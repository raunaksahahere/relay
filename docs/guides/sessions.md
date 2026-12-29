# Sessions, projects and end users

Three headers say where a request belongs:

```python
client.chat.completions.create(
    model="relay/auto", messages=messages,
    extra_headers={
        "X-Relay-Session-Id": "ticket-4711",
        "X-Relay-Project": "support-bot",
        "X-Relay-End-User": user_id,
    },
)
```

**Sessions** in the dashboard then shows each session in order: which model answered, where that changed, failed attempts, the time to the
first output, how many tools were called, tokens and cost. **Projects** and **End users** show who spent what. From a terminal:
`relay sessions`, `relay sessions ticket-4711`, `relay request <id>`.

Conversations in the Playground and agents started with `relay launch` are sessions without further work. Claude Code names its own.

## What to know

- The headers group requests of the team the API key belongs to. They cannot reach another team, and the same name in two teams means
  two sessions.
- They are claims of the caller, not proof. Do not rely on an end user's total for billing if you do not control the client.
- Session and project names are stored as sent: put nothing personal in them.
- An end user is stored as a digest such as `eu_3f…`, different in every team. To find somebody, ask
  `GET /api/teams/{team}/end-user-id?value=…` for their digest.
- Costs come from the usage ledger. The grouping belongs to the request log, so it ends with the team's log retention, while the totals
  under Analytics stay.
- A name that does not fit is refused with `400`, before anything is charged.
