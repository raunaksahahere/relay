"""Where spending is going, by arithmetic that can be followed by hand.

Works on whole days in UTC, as budgets do. A day counts only once it is over, and days before the
first charge do not count at all. A day without charges after that is a real zero. With too little
history there is no answer rather than a guess. Everything here is an estimate; the ledger is not.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from statistics import median
from typing import Any, Literal

Method = Literal["last_week", "same_weekday"]
# A whole week, so that every weekday is in the average once.
WEEK = 7
# Four of each weekday, and a week more to compare the two methods on.
WEEKDAYS = 4 * WEEK
COMPARE = WEEKDAYS + WEEK
# Its error has to be a tenth smaller. Less is chance.
CLEARLY = 0.9
# With fewer trials than this the past errors say nothing about a range.
TRIALS = 8
LONGEST_TRIAL = 14

BASELINE = 28
LEAST_BASELINE = 14
SCORE = 3.5
LEAST_RISE = 0.25
LEAST_MICRO = 100_000


def _mean(values: Sequence[int]) -> int:
    return (2 * sum(values) + len(values)) // (2 * len(values))


def project(history: Sequence[int], days: int, method: Method) -> list[int]:
    """The days that follow the history, the first of them being the day after it."""
    if method == "last_week":
        return [_mean(history[-WEEK:])] * days
    out = []
    for ahead in range(days):
        latest = len(history) + ahead - WEEK * (ahead // WEEK + 1)
        out.append(_mean([history[latest - WEEK * back] for back in range(4)]))
    return out


@dataclass(frozen=True, slots=True)
class Backtest:
    """How the method would have done: at each past day it sees only what came before."""

    method: Method
    trials: int
    # Sum of the errors as a share of what was spent. None: nothing was spent.
    error: float | None
    # Positive: it forecast too much.
    bias: float | None
    ratios: tuple[float, ...]


def backtest(
    history: Sequence[int], method: Method, days: int, first: int | None = None
) -> Backtest:
    days = max(1, min(days, LONGEST_TRIAL))
    start = first or (WEEK if method == "last_week" else WEEKDAYS)
    wrong = over = spent = trials = 0
    ratios = []
    for origin in range(start, len(history) - days + 1):
        guess = project(history[:origin], days, method)
        real = history[origin : origin + days]
        wrong += sum(abs(g - r) for g, r in zip(guess, real, strict=True))
        over += sum(guess) - sum(real)
        spent += sum(real)
        trials += 1
        if sum(guess):
            ratios.append(sum(real) / sum(guess))
    return Backtest(
        method, trials, wrong / spent if spent else None, over / spent if spent else None,
        tuple(sorted(ratios)),
    )  # fmt: skip


def choose(history: Sequence[int], days: int) -> Backtest | None:
    """The plain average, unless weekdays did clearly better on the same past days."""
    if len(history) < WEEK:
        return None
    plain = backtest(history, "last_week", days)
    if len(history) >= COMPARE:
        same = backtest(history, "last_week", days, first=WEEKDAYS)
        weekly = backtest(history, "same_weekday", days)
        if None not in (same.error, weekly.error) and weekly.error < CLEARLY * same.error:  # type: ignore[operator]
            return weekly
    return plain


def _at(ordered: Sequence[float], share: float) -> float:
    return ordered[round(share * (len(ordered) - 1))]


@dataclass(frozen=True, slots=True)
class Outlook:
    """`days` starts with what is still to come today."""

    days: list[int]
    used: Backtest
    low: float
    high: float
    # past_errors: 8 of 10 past trials fell inside. recent_days: a scenario, no statement of odds.
    basis: Literal["past_errors", "recent_days"]


def outlook(history: Sequence[int], today_micro: int, days: int) -> Outlook | None:
    """`days` counts today."""
    used = choose(history, days)
    if used is None:
        return None
    ahead = project(history, days, used.method)
    ahead[0] = max(0, ahead[0] - today_micro)
    if len(used.ratios) >= TRIALS:
        low, high = _at(used.ratios, 0.1), _at(used.ratios, 0.9)
        return Outlook(ahead, used, min(low, 1.0), max(high, 1.0), "past_errors")
    week = sorted(history[-WEEK:])
    typical = _mean(week)
    low, high = (week[1] / typical, week[-2] / typical) if typical else (1.0, 1.0)
    return Outlook(ahead, used, min(low, 1.0), max(high, 1.0), "recent_days")


def reached_at(missing: int, days: Sequence[int], now: datetime, end: datetime) -> datetime | None:
    """When this much more is spent, with each day's spending spread evenly over it.
    None: not before `end`."""
    if missing <= 0:
        return now
    start = now
    for amount in days:
        stop = min(datetime.combine(start.date() + timedelta(days=1), time(), UTC), end)
        if amount >= missing:
            return start + (stop - start) * (missing / amount)
        missing -= amount
        start = stop
        if start >= end:
            return None
    return None


def series(spent: dict[date, int], today: date) -> tuple[date | None, list[int]]:
    """The complete days from the first charge on, gaps filled with zero."""
    first = min((d for d, micro in spent.items() if micro and d < today), default=None)
    if first is None:
        return None, []
    return first, [spent.get(first + timedelta(days=i), 0) for i in range((today - first).days)]


@dataclass(frozen=True, slots=True)
class Expected:
    typical: int
    limit: int


def expected(before: Sequence[int]) -> Expected | None:
    """What a day may cost before it stands out from those before it."""
    if len(before) < LEAST_BASELINE:
        return None
    window = before[-BASELINE:]
    middle = median(window)
    spread = median(abs(v - middle) for v in window) * 1.4826
    if not spread:  # more than half of the days are the same
        spread = sum(abs(v - middle) for v in window) / len(window) * 1.253314
    # All days the same leaves no spread at all. Then only these two decide.
    least = middle + max(LEAST_RISE * middle, LEAST_MICRO)
    return Expected(round(middle), round(max(least, middle + SCORE * spread)))


def anomalies(first: date, history: Sequence[int], today_micro: int) -> list[dict[str, Any]]:
    """Days of the last four weeks that cost far more than those before them. Today is compared
    too: it is not over, but it can only become more."""
    out = []
    values = [*history, today_micro]
    for i in range(max(0, len(values) - BASELINE), len(values)):
        normal = expected(values[:i])
        if normal and values[i] > normal.limit:
            out.append(
                {
                    "day": first + timedelta(days=i),
                    "cost_micro": values[i],
                    "typical_micro": normal.typical,
                    "limit_micro": normal.limit,
                    "complete": i < len(history),
                }
            )
    return out[::-1]
