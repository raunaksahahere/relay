# Keys and ceilings

A budget caps what a team, a key, a project or each end user may spend. Every request must fit in all that apply to it, and Relay
reserves the highest possible cost before each call. This guide is about whom a request counts for. It needs the Rust gateway.

## What a key can be limited to

| Limit | Effect |
| --- | --- |
| Scopes | Which endpoints it may use |
| Allowed models | Aliases or `provider/model`. A bare model name then reaches only the deployments on the list |
| Expiry | It stops by itself |
| Project | Everything it does counts for the project. Another `X-Relay-Project` is refused with `403 project_not_allowed` |
| End user | The same for `X-Relay-End-User`, with `403 end_user_not_allowed`. Kept as a digest |
| Budgets, requests and tokens per minute | Set under **Budgets** and **Rate limits** |

A key **without** a model list can name any enabled model of the team directly, past the policies of your aliases. The page of a
provider says for each model how many active keys can.

## Ceilings for projects

Create a budget that applies to a project. From then on **only keys made for that project may use its name**. A header alone is no proof:
otherwise a client could leave the budget by leaving the header out, or spend the money of another project.

1. Make keys for the project, under **API keys**, *Tie to a project or an end user*.
2. Move the applications to them.
3. Create the budget. What the ledger already shows for the project in this period counts.

A key that is not tied to the project spends from the budgets of the team and of its own, never from the project's.

## Ceilings for each end user

Turn on **For each end user** and the limit holds for each of them separately. A request with an API key must then name one in
`X-Relay-End-User`, or it is refused with `400 end_user_required`. This can be combined with a key or a project.

Relay believes the name your application sends. An application that lets its users choose the header lets them choose the budget: set
it on your server, or give each end user a key tied to them. Requests from the Playground and from experiments belong to a member of the
team and not to an end user, so this ceiling leaves them out; the budgets of the team do not.

## Keys for one task

A key with the scope `keys` can make others that do less, for a job, an agent or a colleague's script:

```bash
curl https://relay.example/api/client/keys -H "Authorization: Bearer $RELAY_API_KEY" -H "Content-Type: application/json" \
  -d '{"name": "nightly report", "scopes": ["chat"], "allowed_models": ["relay/fast"], "expires_in_minutes": 30}'
```

- It never has a scope, model or project that its parent lacks, and it cannot make keys itself.
- It lives for an hour unless you say otherwise, at most a day, and ends with its parent.
- It spends from its parent's budgets and counts against its parent's rate limits. Twenty can be in use at a time.
- `DELETE /api/client/me` with the new key ends it early.

`relay launch` uses this: the agent gets a key for one model that is revoked when the agent ends.

## Replacing a key

After **Rotate**, the old key keeps working for the time you chose. Both then spend from the same budgets and limits.
