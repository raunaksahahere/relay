"""The report of a simulation: what may be compared, and what must not look like a saving."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.routing.replay import Row, report

T0 = datetime(2026, 1, 1, tzinfo=UTC)
PLAIN = {"signals": "recorded"}
PRIORITY = {"strategy": "priority"}


def choice(model: str | None, cost: int | None = None, **more: Any) -> dict[str, Any]:
    return {
        "ranked": [model] if model else [], "excluded": {}, "fallbacks": 0, "bound": False,
        "cost_micro": cost, "latency_ms": None, "samples": 0, **more,
    }  # fmt: skip


def row(i: int, before: Any, after: Any, **more: Any) -> Row:
    seen = {"cost_micro": before["cost_micro"] or 0, "status": "success", "fallbacks": 0,
            "decided": (before["ranked"] or [None])[0]}  # fmt: skip
    return Row(T0 + timedelta(minutes=i), seen, before, after, **more)


def read(rows: list[Row], population: int | None = None, **more: Any) -> dict[str, Any]:
    settings = {"scenario": PLAIN, "baseline": PRIORITY, "candidate": PRIORITY, **more}
    return report(rows, population=population or len(rows), **settings)


def test_only_what_both_serve_is_compared():
    refused = choice(None, excluded={"b/m": ["no_tools", ""], "c/m": ["condition", ""]})
    rows = [row(i, choice("a/m", 100), choice("b/m", 40)) for i in range(40)]
    rows += [row(40 + i, choice("a/m", 1000), refused) for i in range(10)]
    rows += [row(50, choice("a/m"), choice("b/m"))]  # no answer to take tokens from
    rows += [Row(T0, excluded="answered_from_cache")]
    found = read(rows)
    cost = found["cost"]
    assert (cost["matched"], cost["without_tokens"]) == (40, 1)
    assert (cost["baseline_micro"], cost["delta_micro"], cost["delta_share"]) == (4000, -2400, -0.6)
    assert found["lost"]["requests"] == 10 and found["lost"]["observed_micro"] == 10_000
    assert found["lost"]["reasons"] == [
        {"code": "condition", "requests": 10, "capability": False},
        {"code": "no_tools", "requests": 10, "capability": True},
    ]
    assert found["cohort"]["coverage"] == 51 / 52
    assert found["changed"]["moves"][0] == {
        "from": "a/m", "to": "b/m", "requests": 41, "delta_micro": -2400,
    }  # fmt: skip
    assert found["changed"]["moves"][1]["delta_micro"] is None


def test_shorter_and_longer_answers_are_a_scenario_of_other_models():
    def one(i: int) -> Row:
        made = row(i, choice("a/m", 100, cost_range_micro=[80, 120]),
                   choice("b/m", 50, cost_range_micro=[40, 60]))  # fmt: skip
        made.observed["served"] = "a/m"
        return made

    unpriced = row(9, choice("a/m"), choice("b/m"))
    rows = [*map(one, range(3)), unpriced]
    found = read(rows, scenario={**PLAIN, "output_percent": 20})
    # What a/m wrote is known, so only the other model is varied.
    assert [(s["output_percent"], s["baseline_micro"], s["candidate_micro"])
            for s in found["sensitivity"]] == [(80, 300, 120), (100, 300, 150), (120, 300, 180)]  # fmt: skip
    assert found["sensitivity"][1]["delta_micro"] == found["cost"]["delta_micro"]
    assert any("scenario somebody chose" in a for a in found["assumptions"])
    assert read(rows)["sensitivity"] is None


def test_nothing_to_compare_is_not_zero():
    found = read([row(i, choice("a/m", 5), choice(None)) for i in range(3)])
    assert found["cost"]["delta_micro"] is None and found["cost"]["window_delta_micro"] is None
    assert found["lost"]["share"] == 1 and found["candidate"]["top_deployment"] is None
    empty = read([], population=0)
    assert empty["cohort"]["coverage"] is None and empty["confidence"] == "insufficient"


@pytest.mark.parametrize(
    ("count", "confidence"), [(29, "insufficient"), (30, "low"), (99, "low"), (100, "normal")]
)
def test_confidence_follows_the_count(count: int, confidence: str):
    found = read([row(i, choice("a/m", 2), choice("b/m", 1)) for i in range(count)])
    assert found["confidence"] == confidence
    assert (found["cost"]["window_delta_micro"] is None) == (count < 30)


def test_a_sample_speaks_for_the_window_with_an_interval():
    rows = [row(i, choice("a/m", 100), choice("b/m", 100 - i % 10)) for i in range(200)]
    whole, part = read(rows)["cost"], read(rows, population=2000)["cost"]
    assert whole["window_delta_micro"] == whole["delta_micro"] == -900
    assert whole["window_interval_micro"] is None  # nothing was left out
    assert part["window_delta_micro"] == -9000
    low, high = part["window_interval_micro"]
    # The formula for a mean from a finite population: 1.96 * 2000 * sd / sqrt(200) * sqrt(0.9).
    assert low < -9000 < high and (high - low) / 2 == pytest.approx(757, abs=5)


def test_a_budget_is_reached_when_the_next_request_would_exceed_it():
    rows = [row(i, choice("a/m", 10), choice("b/m", 5)) for i in range(10)]
    found = read(rows, budget_micro=50)["budget"]
    at = (T0 + timedelta(minutes=5)).isoformat()
    assert found["baseline"] == {"reached_at": at, "refused": 5, "refused_share": 0.5}
    assert found["candidate"] == {"reached_at": None, "refused": 0, "refused_share": 0.0}
    # Half of the requests in the sample: the money goes twice as fast.
    half = read(rows, population=20, budget_micro=50)["budget"]
    assert half["candidate"]["refused"] == 5


def test_latency_needs_measurements_on_both_sides():
    known = {"latency_ms": 200.0, "samples": 5}
    rows = [row(i, choice("a/m", 1, **known), choice("b/m", 1, **known)) for i in range(30)]
    assert read(rows)["latency"] == {"requests": 30, "baseline_ms": 200, "candidate_ms": 200}
    rows[0].candidate = choice("b/m", 1, latency_ms=200.0, samples=4)
    assert read(rows)["latency"] is None


def test_turns_are_not_compared_with_what_was_picked():
    turns = {"strategy": "weighted_round_robin"}
    found = read([row(0, choice("a/m", 1), choice("a/m", 1))], baseline=turns)
    assert found["agreement"] is None
    assert any("draw" in line for line in found["assumptions"])


def test_shares_and_missing_prices():
    unpriced = {"b/x": ["no_pricing", ""]}
    rows = [row(i, choice("a/m", 1), choice("a/m", 1, excluded=unpriced)) for i in range(3)]
    rows += [row(3, choice("a/n", 1), choice("c/m", 1, excluded=unpriced, fallbacks=1))]
    found = read(rows)
    assert found["baseline"]["top_deployment"] == {"deployment": "a", "share": 1}
    assert found["candidate"]["choices"][0] == {"model": "a/m", "requests": 3, "share": 0.75}
    assert found["candidate"]["missing_price_share"] == 0.5
    assert found["candidate"]["fallback_share"] == 0.25
