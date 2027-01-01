# Costs: what was spent, why it changed, where it is going

**Analytics > Costs**, or `relay costs` and `relay forecast`. Every amount is a sum over the usage ledger. The request log only adds what the ledger does not know, such as the
endpoint, session or prompt. When a request has left the log, its charge stays and is shown as *not recorded*.

## Amounts

| | |
| --- | --- |
| Metered | Tokens reported by the provider, at a known price |
| Estimated | Tokens or price partly assumed |
| Unknown | The call may have been billed. Counted at the most it can have cost |
| Held | Reserved by budgets for calls under way. Not spent |
| Failed, repeated | Parts of the total: attempts that failed, and those after the first. They can overlap |
| Imported | From [other tools](imported-usage.md). Never in the total |

A model without a price cannot be enabled, so nothing counts as free by accident. A lookup of the [semantic cache](semantic-cache.md) is a charge of its own, attempt 0 of its request.

## Why it changed

The difference to the period before is split in a fixed order into volume, mix of models, tokens per request, prices and repeated attempts. The parts add up exactly. Another order would split it
a little differently: it explains a difference and proves no cause.

## Forecast

- A day costs the average of the last seven *complete* days, in UTC. Today counts as spent so far. Before seven days there is no forecast.
- For each budget threshold: the day it would be reached at that rate.
- **Unusual days** need 14 days. A day stands out if its modified z-score (from the median) is above 3.5. If all days cost the same, the mean deviation takes the place of the median one.
- On made-up histories, forecasts 14 days ahead were wrong by 5% of the total (steady), 5% (quiet weekends) and 11% (growing 2% a day, nearly always too low). Harder ones were wrong by 22% (spending that tripled overnight, too low at first), 25% (one day at eight times the usual) and 184% (one charge every tenth day). For rare, large charges, do not rely on the forecast. `apps/api/tests/unit/test_costs.py` repeats these numbers; no real history was available to test on.
  It knows no seasons and no plans.

## Recommendations

Each names its evidence, whether there is enough of it, and which others it overlaps with: savings of overlapping ones do not add up. A cheaper model assumes the same tokens and says nothing about
quality; **Simulate** checks which requests could use it.
