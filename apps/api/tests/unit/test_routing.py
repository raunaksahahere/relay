from uuid import uuid4

import pytest

from app.core.money import Price
from app.resilience.breaker import BreakerConfig
from app.routing.engine import MIN_SAMPLES, evaluate, rank
from app.routing.types import (
    ModelSpec,
    PolicySpec,
    ProviderSpec,
    RequestTraits,
    RuleSpec,
    Signal,
)

TRAITS = RequestTraits(1000, 500, stream=False, custom_temperature=False, has_stop=False)


def model(name: str, price=(100_000, 500_000), provider=None, **changes) -> ModelSpec:
    p = {"id": uuid4(), "slug": name, "name": name, "kind": "mock", "base_url": None,
         "credential_ciphertext": None, "enabled": True, "is_local": False, "priority": 100,
         "weight": 1, "timeout_ms": 1000, "max_concurrency": 10, "breaker": BreakerConfig(),
         **(provider or {})}  # fmt: skip
    m = {"id": uuid4(), "provider": ProviderSpec(**p), "upstream_id": "m", "display_name": "m",
         "context_window": 100_000, "max_output_tokens": 4096, "supports_streaming": True,
         "supports_temperature": True, "supports_stop": True, "quality_tier": 3, "enabled": True,
         "price": Price(1, *price) if price else None, **changes}  # fmt: skip
    return ModelSpec(**m)


def policy(strategy: str, *models: ModelSpec, **kw) -> PolicySpec:
    return PolicySpec(
        "relay/x", strategy, tuple(RuleSpec(m, i, 1) for i, m in enumerate(models)), **kw
    )


def order(p: PolicySpec, signals=None, traits=TRAITS, first=None) -> list[str]:
    d = evaluate(p, traits, signals or {})
    rank(p, d.ranked, first)
    return [c.model.provider.slug for c in d.ranked]


A, B, C = model("a", (300_000, 900_000)), model("b", (100_000, 200_000)), model("c", (0, 0))


def sig(m: ModelSpec, latency=None, errors=0.0, n=100, **kw) -> dict[str, Signal]:
    return {m.ref: Signal(latency_ms=latency, error_rate=errors, samples=n, **kw)}


def test_priority_follows_the_configured_order():
    assert order(policy("priority", B, C, A), sig(B, 9000)) == ["b", "c", "a"]


def test_lowest_cost():
    assert order(policy("lowest_cost", A, B, C)) == ["c", "b", "a"]


def test_lowest_latency():
    signals = sig(A, 100) | sig(B, 300) | sig(C, 200)
    assert order(policy("lowest_latency", B, C, A), signals) == ["a", "c", "b"]


def test_one_lucky_sample_does_not_win():
    signals = sig(A, 200) | sig(B, 220) | sig(C, 1, n=1)
    p = policy("lowest_latency", A, B, C)
    d = evaluate(p, TRAITS, signals)
    rank(p, d.ranked)
    cold = next(c for c in d.ranked if c.model is C)
    assert cold.score == pytest.approx((1 + (MIN_SAMPLES - 1) * 200) / MIN_SAMPLES)


def test_balanced_score_matches_the_documented_formula():
    signals = sig(A, 100, availability=1.0) | sig(B, 200, errors=0.5, availability=0.5)
    p = policy("balanced", A, B)
    d = evaluate(p, TRAITS, signals)
    rank(p, d.ranked)
    b = next(c for c in d.ranked if c.model is B)
    assert b.parts == {"cost": 1.0, "latency": 0.5, "errors": 0.5, "availability": 0.5}
    assert b.score == pytest.approx(0.3 * 1 + 0.3 * 0.5 + 0.2 * 0.5 + 0.2 * 0.5)


def test_weights_change_the_winner():
    signals = sig(A, 100) | sig(B, 1000)
    zero = {"cost": 0, "latency": 0, "errors": 0, "availability": 0}
    assert order(policy("balanced", A, B, weights=zero | {"latency": 1}), signals)[0] == "a"
    assert order(policy("balanced", A, B, weights=zero | {"cost": 1}), signals)[0] == "b"


def test_half_open_candidates_rank_lower():
    signals = sig(A, 100, breaker="half_open") | sig(B, 100)
    same_price = model("b", (300_000, 900_000))
    assert order(policy("balanced", A, same_price), signals) == ["b", "a"]


def test_round_robin_pick_goes_first():
    assert order(policy("weighted_round_robin", A, B, C), first=B.ref)[0] == "b"


def test_ties_are_deterministic():
    twin = [model(x) for x in "xyz"]
    assert order(policy("lowest_cost", *twin)) == ["x", "y", "z"]


@pytest.mark.parametrize(
    ("changes", "traits", "signal", "reason"),
    [
        ({"provider": {"enabled": False}}, {}, {}, "provider_disabled"),
        ({"enabled": False}, {}, {}, "model_disabled"),
        ({"provider": {"kind": "openai"}}, {}, {}, "not_configured"),
        ({"price": None}, {}, {}, "no_pricing"),
        ({"supports_streaming": False}, {"stream": True}, {}, "no_streaming"),
        (
            {"supports_temperature": False},
            {"custom_temperature": True},
            {},
            "unsupported_parameter",
        ),
        ({"supports_stop": False}, {"has_stop": True}, {}, "unsupported_parameter"),
        ({"max_output_tokens": 100}, {}, {}, "output_limit"),
        ({"context_window": 1200}, {}, {}, "context_window"),
        ({}, {}, {"breaker": "open"}, "circuit_open"),
        ({}, {}, {"health": "down"}, "unhealthy"),
    ],
)
def test_exclusion_reasons(changes, traits, signal, reason):
    m = model("m1", **changes)
    base = {"input_tokens": 1000, "max_tokens": 500, "stream": False,
            "custom_temperature": False, "has_stop": False}  # fmt: skip
    d = evaluate(policy("priority", m), RequestTraits(**(base | traits)), {m.ref: Signal(**signal)})
    assert not d.ranked and d.excluded[0].excluded == reason and d.excluded[0].detail
    assert d.as_json()["selected"] is None


def test_local_only():
    local = model("l", provider={"is_local": True})
    p = policy("priority", A, local, local_only=True)
    assert order(p) == ["l"]
    d = evaluate(policy("priority", A), TRAITS, {}, team_local_only=True)
    assert d.excluded[0].excluded == "local_only"


def test_unknown_health_does_not_exclude():
    assert order(policy("priority", A), {A.ref: Signal(health="unknown")}) == ["a"]
