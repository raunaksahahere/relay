# Refused by a budget or a limit

- **402 `budget_exceeded`**: the highest possible cost of the call must fit in what is left, not the
  likely cost. Budgets page: spent and reserved. Lower `max_tokens`, or raise the budget.
- Reserved stays high with no traffic: the worker settles holds left by a stopped gateway after
  their deadline plus `RELAY_RESERVATION_GRACE_SECONDS`. Check `docker compose ps worker`.
- **429**: Rate limits page. A burst smaller than the client's parallelism refuses the start of
  each wave.
