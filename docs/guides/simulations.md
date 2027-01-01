# Simulations: try a routing policy on past requests

**Routing > Simulations** answers "what would this policy have done with last week's requests?" without sending any. It is a replay of decisions and an *estimate* of cost. It says
nothing about the quality of answers, and your live results can differ. It needs the Rust gateway.

## Run one

Edit a policy and choose **Simulate** (nothing is saved), or **New simulation**, or follow the link of a [cost recommendation](costs.md). Choose the strategy, the alias the requests were sent to, the
period (up to 90 days) and the sample (up to 5,000 requests). Under **What if**: deployments that are down, prices in percent of today's, a budget, and whether health and latency are the recorded
ones, those of this moment, or ignored. **Answers of other models (± %)** adds two scenarios to the result: the cost if every model other than the one that answered wrote that much less, or more.
You choose the number; nothing was measured that says a model would.

```bash
relay simulate start --alias relay/auto --strategy lowest_cost --days 7 --wait
relay simulate start --policy new-policy.json --down openai --price anthropic/claude-haiku-5-5=150
relay simulate start --strategy lowest_cost --output-change 20
relay simulate results <id> --show lost
```

Starting and cancelling from the command line needs a key with the scope `simulate`, which a sign-in with `relay login` does not grant. Reading needs `read`.

## Read the result

- **Three things are kept apart**: what really happened (log and ledger), what the saved policy decides in the replay, and what the tried policy decides.
- **Cost** compares only requests that *both* policies serve, each with the tokens it really had.
- **No longer served** counts requests the tried policy has no model for. They are never counted as a saving. **Show them** gives the reason for each model.
- **Decides as Relay did then** tells how well the replay of the saved policy matches the past. If it is low, for example because the configuration has changed, distrust the rest.
- With fewer than 30 replayed requests the page says that nothing can be concluded, and below 100 to take care.
- The interval for a sample covers the sampling only, not the assumptions.

**Open as draft** puts the policy into the editor. Requests are routed as before until you save it there.

## What is assumed

- The same function decides that decides live requests, with the permissions the API keys have *now*.
- Another model would have needed the same number of tokens.
- Requests answered from a cache, refused before routing, or recorded without the facts that routing needs are left out and counted. Requests from before 0.6.0 lack some facts; they are named as unknown.
- The latency in the report is what the first choices had *measured before*, not what the requests would have taken.
- A model without a price is not a candidate, and is listed as such. It never counts as free.
- Latency is recorded to a tenth of a millisecond, so models closer than that may swap places.
- Fallbacks are counted as available, not tried: nobody knows whether another provider would have failed.

## What it touches

It reads metadata of the request log, never content. It calls no provider and no tool, and does not change limits, budgets, the ledger, circuits, caches or policies; a test compares all of Redis and every
other table before and after. Two run at once per team, 50 are kept, each for 7 days (at most 30). If the configuration changes while one runs, or its author loses access, it stops.
