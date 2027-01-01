"""Why one period cost more or less than another, split so that the parts add up exactly.

The order is fixed: more requests, then other models, then more tokens per request, then other
prices. Each part is worked out with what comes after it still at the earlier value, so another
order would move small amounts between the parts. A model used in only one of the periods counts
as a change of models.
"""

from dataclasses import dataclass
from fractions import Fraction

Rates = tuple[Fraction, Fraction, Fraction]  # microdollars per token: input, cached input, output
PARTS = ("volume", "models", "input", "output", "prices", "repeats", "other")


@dataclass(frozen=True, slots=True)
class Usage:
    """First attempts with one model in one period."""

    requests: int
    cost: int
    # Full input, input from the provider's cache, output.
    tokens: tuple[int, int, int]
    # Averages over these tokens. None: the prices are gone, for example with the deployment.
    rates: Rates | None

    @property
    def listed(self) -> Fraction:
        """What the tokens cost at list price. Without prices, what was charged."""
        if self.rates is None:
            return Fraction(self.cost)
        return sum((t * r for t, r in zip(self.tokens, self.rates, strict=True)), Fraction())


def _whole(parts: dict[str, Fraction], total: int) -> dict[str, int]:
    """Rounds so that the sum stays the same: the largest remainders go up."""
    out = {k: v.numerator // v.denominator for k, v in parts.items()}
    order = sorted(parts, key=lambda k: (out[k] - parts[k], PARTS.index(k)))
    for k in order[: total - sum(out.values())]:
        out[k] += 1
    return out


def explain(
    before: dict[str, Usage], after: dict[str, Usage], repeats_before: int, repeats_after: int
) -> dict[str, int] | None:
    """None if there were no requests before, so there is nothing to compare with."""
    n0 = sum(u.requests for u in before.values())
    n1 = sum(u.requests for u in after.values())
    if not n0:
        return None
    parts = dict.fromkeys(PARTS, Fraction())
    average = sum((u.listed for u in before.values()), Fraction()) / n0
    parts["volume"] = (n1 - n0) * average
    parts["models"] = -n1 * average
    for name, new in after.items():
        old = before.get(name)
        if not new.requests:
            continue
        if old is None or not old.requests:
            parts["models"] += new.listed
            continue
        parts["models"] += new.requests * old.listed / old.requests
        if old.rates is None or new.rates is None:
            parts["other"] += new.listed - new.requests * old.listed / old.requests
            continue
        for i, part in enumerate(("input", "input", "output")):
            # Without tokens of this kind before there is no earlier price to speak of.
            price = old.rates[i] if old.tokens[i] else new.rates[i]
            usual = Fraction(new.requests * old.tokens[i], old.requests)
            parts[part] += (new.tokens[i] - usual) * price
            parts["prices"] += new.tokens[i] * (new.rates[i] - price)
    parts["repeats"] = Fraction(repeats_after - repeats_before)
    # Charges that are not tokens times price: cache writes, long prompts, estimates, rounding.
    parts["other"] += sum((u.cost - u.listed for u in after.values()), Fraction())
    parts["other"] -= sum((u.cost - u.listed for u in before.values()), Fraction())
    total = (
        sum(u.cost for u in after.values()) + repeats_after
        - sum(u.cost for u in before.values()) - repeats_before
    )  # fmt: skip
    return _whole(parts, total)
