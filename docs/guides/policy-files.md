# Policy files

A policy file is a team's routing, guardrails, team-wide limits and budgets as one JSON document. Use it to review a change before it applies, to keep the
policy under version control, or to bring it from a test team to a production team. The page is **Control > Policy file**.

```json
{
  "relay": "relay.policy/v1",
  "requires": {
    "local_only": false,
    "models": [{"model": "openai/gpt-x", "kind": "chat"}],
    "credentials": [{"provider": "openai", "preset": "openai", "credential": "secret://providers/openai"}]
  },
  "aliases": [{"alias": "relay/auto", "strategy": "priority", "rules": [
    {"model": "openai/gpt-x", "conditions": {"max_input_tokens": 8000}}
  ]}],
  "guardrails": [],
  "limits": {"rpm": 600},
  "budgets": [{"name": "Team", "period": "monthly", "limit_usd": "200"}]
}
```

**Export** writes the file with every setting spelled out. Fields you leave out take their defaults.

## What is in it

| Section | Contents |
| --- | --- |
| `aliases` | Routing policies, with strategy, weights, [conditions](routing.md), fallback and `local_only`. `relay/auto` has to be there |
| `guardrails` | [Rules](guardrails.md). A list of words is in the file as you entered it |
| `limits` | Requests and tokens per minute of the whole team |
| `budgets` | Of the team, of projects and per end user |
| `requires` | What the file needs. It is checked on import and never creates or changes anything |

A section that is left out stays as it is. A section that is there is **complete**: what it does not list is removed. `"budgets": []` removes every budget in the
file's reach.

Not in it: credentials, provider addresses, models and their prices, provider quotas, keys and the budgets and limits of single keys, members, and team settings.
`secret://providers/openai` only names the credential that is needed. You enter it on the provider's page.

## Importing

1. Paste or choose the file. Relay checks it and shows every change, with the old and the new value. Changes that weaken a control, such as a higher budget, a
   guardrail that is no longer enforced or an alias that is no longer `local_only`, are marked.
2. **Apply** writes all of it in one transaction, or nothing. It applies to the next request on every gateway.

The import is refused if

- a model is not configured here, or has the same name but another kind or another number of dimensions, because vectors of different models do not mix;
- the file comes from a team that uses local models only and this team does not;
- the configuration changed after the preview (`409 configuration_changed`);
- the file has an unknown field or another version.

A model without credential or price, or one that is turned off, is a warning: the policy applies and routing leaves the model out, as it always does.

Budgets are matched by period, project and end-user scope, so what has been spent and reserved stays with them. Owners and admins can apply a file, developers
and viewers can export and preview. Each import is in the audit log.

## Going back

Each import keeps the state before and after it, up to 100 revisions. **Restore** loads one as a file, with the same preview, and applying it is a new revision.
A model that has been deleted since has to be added again first. Changes made on the other pages are not revisions by themselves; the next import keeps the state
they led to.

## Over the API

The dashboard's API is the only way in, with a signed-in session. API keys cannot read or change policy.

| Call | Does |
| --- | --- |
| `GET /api/teams/{team}/policy` | Export |
| `POST /api/teams/{team}/policy/preview` `{"document"}` | `changes`, `problems`, `warnings` and `base_version` |
| `POST /api/teams/{team}/policy/apply` `{"document", "base_version", "note"}` | Apply what was shown |
| `GET /api/teams/{team}/policy/revisions` and `/revisions/{number}` | List, and one as a file |
