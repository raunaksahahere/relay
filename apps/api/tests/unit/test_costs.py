"""The arithmetic behind cost intelligence. No database."""

import random
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction

from app.billing import forecast as f
from app.billing.explain import PARTS, Usage, explain

DAY = date(2026, 3, 1)
# Method, trials, error and bias of forecasts 14 days ahead. A steady rise is forecast too low.
EXPECTED_ERRORS = {
    "steady": ("last_week", 70, 0.051, -0.003),
    "weekends": ("same_weekday", 49, 0.05, -0.011),
    "growing": ("last_week", 70, 0.112, -0.107),
    "one spike": ("same_weekday", 49, 0.25, -0.064),
    "tripled": ("last_week", 70, 0.221, -0.178),
    "every tenth day": ("last_week", 70, 1.837, 0.0),
}


def noisy(days: int, seed: int = 7, weekly: float = 1.0, growth: float = 0.0) -> list[int]:
    """Spending with a weekly shape and noise of up to 10%. The same for the same seed."""
    rng = random.Random(seed)
    return [
        round(10_000_000 * (weekly if i % 7 >= 5 else 1) * (1 + growth * i) * rng.uniform(0.9, 1.1))
        for i in range(days)
    ]


# --- forecast --------------------------------------------------------------------------------


def test_too_little_history_gives_no_forecast():
    assert f.outlook([], 0, 10) == f.outlook([0] * 30, 0, 10) == "no_spending"
    assert f.outlook([5], 0, 10) == f.outlook([5] * 13, 0, 10) == "few_days"
    assert isinstance(f.outlook([5] * 14, 0, 10), f.Outlook)


def every(days: int, amount: int = 10_000_000, total: int = 84) -> list[int]:
    return [0 if i % days else amount for i in range(total)][::-1]


def test_history_that_supports_no_forecast():
    usual = noisy(84)
    for history, reason in {
        "one active day": ([10**7] + [0] * 29, "few_active_days"),
        "every tenth day": (every(10), "few_active_days"),
        "every third day": (every(3), "sparse"),
        "tripled two days ago": ([*usual[:-2], *(3 * v for v in usual[-2:])], "recent_change"),
        "stopped two days ago": ([*usual[:-2], 0, 0], "recent_change"),
        "a price at a quarter": ([*usual[:-3], *(v // 4 for v in usual[-3:])], "recent_change"),
        "a spike yesterday": ([*usual[:-1], 5 * usual[-1]], "recent_spike"),
        "15% more every day": ([round(10**6 * 1.15**i) for i in range(60)], "recent_change"),
        "mostly nothing, then a lot": (
            [10**6 if i % 9 else 10**8 for i in range(89)], "irregular"),
    }.values():  # fmt: skip
        assert f.outlook(history, 0, 14) == reason, (reason, history)
    assert f.outlook(usual, 0, 14, unknown=0.4) == "unknown_charges"


def test_history_that_does():
    usual = noisy(84)
    for history in (
        usual,
        noisy(84, weekly=0.0),  # weekdays only
        every(7),  # one weekday only, which the past bears out
        noisy(84, growth=0.02),
        [*usual[:-8], 5 * usual[-8], *usual[-7:]],  # a spike that is over
        [*usual[:-8], *(3 * v for v in usual[-8:])],  # and after a week it is no longer new
    ):
        found = f.outlook(history, 0, 14)
        assert isinstance(found, f.Outlook), found
        assert found.low <= 1 <= found.high
    assert isinstance(f.outlook(usual, 0, 14, unknown=0.3), f.Outlook)


def test_a_short_history_is_tried_on_nearer_days():
    b = f.backtest(noisy(14), "last_week", 14)
    assert (b.days, b.trials) == (3, 5)
    assert b.total_error < b.error and b.miss_micro > 0


def test_the_method_is_chosen_by_what_it_would_have_got_wrong():
    flat, weekly = noisy(70), noisy(70, weekly=0.2)
    assert f.choose(weekly, 7).method == "same_weekday"
    # Without a weekly shape the average of a week is the steadier of the two.
    assert f.choose(flat, 3).method == "last_week"
    assert f.choose(noisy(f.COMPARE - 1, weekly=0.2), 7).method == "last_week"


def test_backtests_on_generated_history():
    """The errors the documentation quotes (docs/guides/costs.md)."""
    found = {}
    spike, tripled = noisy(90), noisy(90)
    spike[60] *= 8
    tripled[60:] = [3 * day for day in tripled[60:]]
    for name, history in {
        "steady": noisy(90), "weekends": noisy(90, weekly=0.3), "growing": noisy(90, growth=0.02),
        "one spike": spike, "tripled": tripled,
        "every tenth day": [0 if i % 10 else 10_000_000 for i in range(90)],
    }.items():  # fmt: skip
        b = f.choose(history, 14)
        found[name] = (b.method, b.trials, round(b.error, 3), round(b.bias, 3))
    assert found == EXPECTED_ERRORS


def test_a_backtest_never_sees_what_it_forecasts():
    history = noisy(40)
    seen = []
    real = f.project
    try:
        f.project = lambda past, days, method: seen.append(list(past)) or real(past, days, method)
        f.backtest(history, "last_week", 7)
    finally:
        f.project = real
    assert seen == [history[:n] for n in range(7, 34)]


def test_weekdays_line_up_across_the_horizon():
    history = [i % 7 for i in range(35)]
    assert f.project(history, 21, "same_weekday") == [i % 7 for i in range(35, 56)]


def test_no_spending_is_no_error_and_no_division_by_zero():
    b = f.backtest([0] * 30, "last_week", 7)
    assert (b.error, b.bias, b.ratios) == (None, None, ())
    assert b.total_error is None and b.miss_micro == 0


def test_today_counts_what_it_has_already_spent():
    assert f.outlook([100] * 14, 30, 3).days == [70, 100, 100]
    assert f.outlook([100] * 14, 500, 3).days == [0, 100, 100]


def test_when_a_threshold_is_reached():
    now = datetime(2026, 3, 10, 12, tzinfo=UTC)
    end = datetime(2026, 4, 1, tzinfo=UTC)
    assert f.reached_at(0, [10], now, end) == now
    assert f.reached_at(5, [10, 24], now, end) == now + timedelta(hours=6)
    assert f.reached_at(22, [10, 24], now, end) == datetime(2026, 3, 11, 12, tzinfo=UTC)
    assert f.reached_at(35, [10, 24], now, end) is None
    # Not after the period, when the budget starts again.
    assert f.reached_at(20, [10, 24], now, datetime(2026, 3, 11, tzinfo=UTC)) is None


def test_days_before_the_first_charge_do_not_count_and_gaps_do():
    today = DAY + timedelta(days=5)
    spent = {DAY - timedelta(days=9): 0, DAY: 4, DAY + timedelta(days=2): 6, today: 99}
    assert f.series(spent, today) == (DAY, [4, 0, 6, 0, 0])
    assert f.series({today: 5}, today) == (None, [])


# --- anomalies -------------------------------------------------------------------------------


def test_a_spike_stands_out_and_noise_does_not():
    history = noisy(40)
    assert f.anomalies(DAY, history, 0) == []
    history[30] *= 4
    (one,) = f.anomalies(DAY, history, 0)
    assert one["day"] == DAY + timedelta(days=30) and one["complete"]
    assert one["cost_micro"] > one["limit_micro"] > one["typical_micro"]


def test_days_that_are_all_the_same_need_a_real_rise():
    same = [1_000_000] * 20
    assert f.anomalies(DAY, [*same, 1_100_000], 0) == []
    assert f.anomalies(DAY, [*same, 1_250_001], 0) != []
    # More than half are the same, so the median of the distances is zero.
    assert f.expected([*same, 5_000_000]).limit >= 1_250_000


def test_anomalies_need_two_weeks_and_ignore_cents():
    assert f.expected([1] * 13) is None
    assert f.anomalies(DAY, [10] * 20, 10 * 50) == []


def test_today_is_an_anomaly_as_soon_as_it_is_too_much():
    (one,) = f.anomalies(DAY, [1_000_000] * 14, 3_000_000)
    assert one["day"] == DAY + timedelta(days=14) and not one["complete"]


# --- why it changed --------------------------------------------------------------------------


def usage(requests: int, tokens: tuple[int, int, int], rates=(1, 0, 2), extra: int = 0) -> Usage:
    r = tuple(Fraction(x) for x in rates)
    return Usage(
        requests, sum(t * x for t, x in zip(tokens, rates, strict=True)) + extra, tokens, r
    )


def only(parts: dict[str, int], **expected: int) -> bool:
    return parts == {**dict.fromkeys(PARTS, 0), **expected}


BASE = {"a": usage(10, (100, 0, 50)), "b": usage(10, (10, 0, 5))}


def test_each_cause_alone_lands_in_its_own_part():
    assert only(explain(BASE, BASE, 5, 5))
    twice = {"a": usage(20, (200, 0, 100)), "b": usage(20, (20, 0, 10))}
    assert only(explain(BASE, twice, 0, 0), volume=220)
    moved = {"a": usage(20, (200, 0, 100))}
    assert only(explain(BASE, moved, 0, 0), models=180)
    longer = {**BASE, "a": usage(10, (100, 0, 80))}
    assert only(explain(BASE, longer, 0, 0), output=60)
    prompts = {**BASE, "a": usage(10, (130, 0, 50))}
    assert only(explain(BASE, prompts, 0, 0), input=30)
    dearer = {**BASE, "a": usage(10, (100, 0, 50), (3, 0, 2))}
    assert only(explain(BASE, dearer, 0, 0), prices=200)
    assert only(explain(BASE, BASE, 0, 7), repeats=7)
    assert only(explain(BASE, {**BASE, "a": usage(10, (100, 0, 50), extra=9)}, 0, 0), other=9)


def test_the_parts_always_add_up():
    rng = random.Random(3)

    def period() -> dict[str, Usage]:
        out = {}
        for name in rng.sample("abcde", rng.randrange(0, 5)):
            tokens = tuple(rng.choice((0, rng.randrange(1, 10**6))) for _ in range(3))
            rates = tuple(Fraction(rng.randrange(0, 10**7), 10**6) for _ in range(3))
            cost = rng.randrange(0, 10**7)
            known = rates if rng.random() < 0.8 else None
            out[name] = Usage(rng.randrange(1, 1000), cost, tokens, known)
        return out

    for _ in range(500):
        before, after = period(), period()
        again = rng.randrange(1000), rng.randrange(1000)
        parts = explain(before, after, *again)
        if not before:
            assert parts is None
            continue
        total = sum(u.cost for u in after.values()) - sum(u.cost for u in before.values())
        assert sum(parts.values()) == total + again[1] - again[0]


def test_a_model_without_prices_is_not_blamed_on_anything():
    before = {"a": Usage(10, 100, (0, 0, 0), None)}
    after = {"a": Usage(10, 150, (0, 0, 0), None)}
    assert only(explain(before, after, 0, 0), other=50)
