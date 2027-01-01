"""Where spending is going, by arithmetic that can be followed by hand.

Works on whole days in UTC, as budgets do. A day counts only once it is over, and days before the
first charge do not count at all. A day without charges after that is a real zero. With too little
history, or a kind of history that its own past forecasts failed on, there is a reason instead of a
guess. Everything here is an estimate; the ledger is not.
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

# When there is no forecast. Set by what they mean, before anything was measured with them.
LEAST_DAYS = 2 * WEEK  # less cannot even tell one week from the next
LEAST_ACTIVE = 7  # days with charges among the recent ones
OFTEN = 0.5  # of the recent days; fewer only if the same weekdays keep coming back
MOST_ERROR = 1 / 3  # of the real total, on average over its own past forecasts
MOST_UNKNOWN = 1 / 3  # of recent spending
LEVEL = 2  # times as much as on both of the same weekdays before, or as little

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
    # The days together instead of each: what is off in a month's total. A share, and money.
    total_error: float | None
    miss_micro: int | None
    days: int


def backtest(
    history: Sequence[int], method: Method, days: int, first: int | None = None
) -> Backtest:
    # With a short history nearer days are tried, so that there is something to go by.
    days = max(1, min(days, LONGEST_TRIAL, (len(history) - WEEK) // 2))
    start = first or (WEEK if method == "last_week" else WEEKDAYS)
    wrong = over = missed = spent = trials = 0
    ratios = []
    for origin in range(start, len(history) - days + 1):
        guess = project(history[:origin], days, method)
        real = history[origin : origin + days]
        wrong += sum(abs(g - r) for g, r in zip(guess, real, strict=True))
        over += sum(guess) - sum(real)
        missed += abs(sum(guess) - sum(real))
        spent += sum(real)
        trials += 1
        if sum(guess):
            ratios.append(sum(real) / sum(guess))
    return Backtest(
        method, trials, wrong / spent if spent else None, over / spent if spent else None,
        tuple(sorted(ratios)), missed / spent if spent else None,
        round(missed / trials) if trials else None, days,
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


@dataclass(frozen=True, slots=True)
class Outlook:
    """`days` starts with what is still to come today."""

    days: list[int]
    used: Backtest
    low: float
    high: float
    # past_errors: every past trial fell inside. Trials overlap and the past is short, so new ones
    # fall outside more often than that sounds (benchmarks/forecast.py counts how often).
    # recent_days: a scenario, no statement of odds.
    basis: Literal["past_errors", "recent_days"]


Reason = Literal[
    "no_spending", "few_days", "few_active_days", "sparse", "unknown_charges", "recent_change",
    "recent_spike", "irregular",
]  # fmt: skip


def changed_level(history: Sequence[int]) -> bool:
    """Whether the last two days or more are far from both of the same weekdays before them, all
    in one direction. The last week then holds days of two kinds, and its average is neither. One
    such day is a spike, and after a week of them they are the usual."""
    weeks = 1 if len(history) < 3 * WEEK else 2
    if len(history) < WEEK * weeks + 2:
        return False
    least = _mean(history[-WEEK:]) / 4  # of a few cents everything is a multiple

    def direction(i: int) -> int:
        before = [history[i - WEEK * back] for back in range(1, weeks + 1)]
        if history[i] > LEVEL * max(before) and history[i] - max(before) > least:
            return 1
        if history[i] * LEVEL < min(before) and min(before) - history[i] > least:
            return -1
        return 0

    return direction(-1) != 0 and direction(-1) == direction(-2)


def spiked(history: Sequence[int]) -> bool:
    """Whether the average of the last week is that of a few unusual days in it."""
    start = len(history) - WEEK
    odd = sum(
        bool((normal := expected(history[:i])) and history[i] > normal.limit)
        for i in range(start, len(history))
    )
    return 0 < odd <= WEEK // 2


def unsuitable(history: Sequence[int], used: Backtest | None, unknown: float = 0) -> Reason | None:
    """Why these days support no forecast. The order is from the plainest reason to the finest."""
    if not any(history):
        return "no_spending"
    if used is None or len(history) < LEAST_DAYS:
        return "few_days"
    recent = history[-WEEKDAYS:]
    active = sum(v > 0 for v in recent)
    weekly = used.method == "same_weekday"
    # Once a week is few days too, but a weekday that keeps coming back was tried and held.
    if active < LEAST_ACTIVE and not (weekly and active >= len(recent) // WEEK):
        return "few_active_days"
    if active < OFTEN * len(recent) and not weekly:
        return "sparse"
    if unknown > MOST_UNKNOWN:
        return "unknown_charges"
    if changed_level(history):
        return "recent_change"
    if not weekly and spiked(history):
        return "recent_spike"
    if used.total_error is None or used.total_error > MOST_ERROR:
        return "irregular"
    return None


def outlook(
    history: Sequence[int], today_micro: int, days: int, unknown: float = 0
) -> Outlook | Reason:
    """`days` counts today. `unknown` is the share of recent spending nobody confirmed."""
    used = choose(history, days)
    reason = unsuitable(history, used, unknown)
    if reason or used is None:
        return reason or "few_days"
    ahead = project(history, days, used.method)
    ahead[0] = max(0, ahead[0] - today_micro)
    if len(used.ratios) >= TRIALS:
        low, high = used.ratios[0], used.ratios[-1]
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
