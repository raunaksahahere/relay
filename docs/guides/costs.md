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

- A day costs the average of the last seven *complete* days, in UTC, or of the last four of each weekday if that did clearly better on past days. Today counts as spent so far.
- **Often there is no forecast, on purpose.** Then the page says "Insufficient spending history for a reliable forecast.", why, and what was spent so far. There is none with:
  - fewer than 14 complete days since the first charge, or charges on fewer than 7 of the last 28 days
  - charges on fewer than half of the days, unless the same weekdays keep coming back
  - more than a third of recent spending from attempts whose real cost is unknown
  - an abrupt change in the last days (twice or half of both same weekdays before), until a week at the new level has passed
  - one to three unusual days within the last week
  - past forecasts of this spending that missed the real total by more than a third on average
- The range holds every forecast this method would have made for past days. New ones fall outside more often than that sounds: see "Real total in the range" below.
- For each budget threshold: the day it would be reached at that rate.
- **Unusual days** need 14 days. A day stands out if its modified z-score (from the median) is above 3.5. If all days cost the same, the mean deviation takes the place of the median one.
- It knows no seasons and no plans.

How good it is, on 300 made-up histories of each kind, cut at a random day between the 3rd and the 120th. The forecast is of the total of the 14 days after the cut, which it never saw. Around $10 a day is usual.

| Spending | Gets a forecast | Off by (WAPE) | Mean error | Real total in the range | Withheld ones would have been off by |
| --- | ---: | ---: | ---: | ---: | ---: |
| no spending | 0% | – | – | – | – |
| one active day | 0% | – | – | – | – |
| one charge every ten days | 0% | – | – | – | 86% |
| steady | 87% | 5% | $7.56 | 86% | 6% |
| quiet weekends | 90% | 4% | $5.02 | 82% | 6% |
| one job a week | 63% | 9% | $12.84 | 70% | 14% |
| monthly season | 91% | 15% | $20.96 | 73% | 30% |
| spikes | 35% | 27% | $48.43 | 67% | 45% |
| gradual growth (0.5-2% a day) | 74% | 14% | $55.80 | 90% | 13% |
| rapid growth (5-15% a day) | 1% | 53% | $359.20 | 0% | 77% |
| abrupt change (x3-x8, or as much less) | 56% | 30% | $106.58 | 55% | 26% |
| price change (x1.25-x2, or as much less) | 80% | 10% | $16.35 | 74% | 20% |
| bursts | 1% | 83% | $96.04 | 100% | 84% |
| steady, up to all charges unknown | 26% | 6% | $7.79 | 90% | 6% |
| **all** | 43% | 15% | $29.10 | | 77% |

Read both sides: most of the improvement comes from *not answering*. Without these rules the same histories would be off by 77%, mostly because of rapid growth, where the sums are largest. Where 1% get a forecast, that is three histories. A forecast of growing or freshly changed spending is still poor, and a change after the cut cannot be foreseen.
The mix of kinds is arbitrary, so the last row describes no real team, and no real history was available. WAPE is the sum of the errors as a share of the sum spent.
`benchmarks/forecast.py` repeats this. The first version of the rules said "8 of 10" of a range that in truth mostly held 47 to 83% of the totals; the range is wider now, and these numbers are from new histories.

## Recommendations

Each names its evidence, whether there is enough of it, and which others it overlaps with: savings of overlapping ones do not add up. A cheaper model assumes the same tokens and says nothing about
quality; **Simulate** checks which requests could use it. For the [experimental](semantic-cache.md) semantic cache you are asked to review what it matched only after 100 matches with the present settings, and only if they were worth more than *all* its lookups cost. Money says nothing about wrong answers, so compare them before serving. Turning it off is recommended if it is less.
