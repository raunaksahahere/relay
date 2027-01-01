"""What a replay of past requests under two policies comes to. Pure: rows in, report out.

Costs are compared over the requests that both policies would have served and whose tokens are
known. Requests that only one of them serves are a change in service and are counted apart, so
refusing requests never looks like saving money.
"""

import math
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from statistics import median
from typing import Any

FEW, ENOUGH = 30, 100
MIN_SAMPLES = 5  # measurements behind a latency, as in routing.rs

# What a model lacks, in contrast to what is wrong with it now or what the policy says.
CAPABILITIES = frozenset({
    "wrong_kind", "other_vector_space", "unsupported_parameter", "no_streaming", "no_tools",
    "no_tool_choice", "no_streaming_tools", "no_parallel_tools", "foreign_tool_calls",
    "no_json_mode", "no_json_schema", "no_strict_schema", "incompatible_features",
    "foreign_reasoning", "no_messages", "no_responses", "no_reasoning_effort", "no_vision",
    "no_image_detail", "no_image_bound", "image_limit", "output_limit", "context_window",
})  # fmt: skip


@dataclass(slots=True)
class Row:
    at: datetime
    observed: dict[str, Any] | None = None
    baseline: dict[str, Any] | None = None
    candidate: dict[str, Any] | None = None
    excluded: str | None = None
    unknown: list[str] = field(default_factory=list)


def first(choice: dict[str, Any]) -> str | None:
    return choice["ranked"][0] if choice["ranked"] else None


def _share(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def _side(rows: list[Row], name: str) -> dict[str, Any]:
    choices = [getattr(r, name) for r in rows]
    picked = Counter(ref for c in choices if (ref := first(c)))
    by_deployment = Counter(ref.split("/", 1)[0] for c in choices if (ref := first(c)))
    served = sum(picked.values())
    why = Counter((ref, code) for c in choices for ref, (code, _) in c["excluded"].items())
    evaluated = sum(len(c["ranked"]) + len(c["excluded"]) for c in choices)
    unpriced = sum(n for (_, code), n in why.items() if code == "no_pricing")
    return {
        "routable": served,
        "choices": [
            {"model": ref, "requests": n, "share": n / served}
            for ref, n in sorted(picked.items(), key=lambda i: (-i[1], i[0]))
        ],
        "top_deployment": (
            {"deployment": top[0], "share": top[1] / served}
            if (top := min(by_deployment.items(), key=lambda i: (-i[1], i[0]), default=None))
            else None
        ),
        "with_fallback": sum(c["fallbacks"] > 0 for c in choices),
        "fallback_share": _share(sum(c["fallbacks"] > 0 for c in choices), served),
        "exclusions": [
            {"model": ref, "code": code, "requests": n, "capability": code in CAPABILITIES}
            for (ref, code), n in sorted(why.items(), key=lambda i: (-i[1], i[0]))
        ],
        "missing_price_share": _share(unpriced, evaluated),
    }


def _sensitivity(rows: list[Row], by: int) -> list[dict[str, Any]] | None:
    """The comparison again, if every model other than the one that answered wrote less, or more.
    The one that answered wrote what it wrote."""
    sums = [[0, 0] for _ in range(3)]
    seen = False
    for r in rows:
        sides = r.baseline, r.candidate
        if any(s is None or s["cost_micro"] is None or not s.get("cost_range_micro")
               for s in sides):  # fmt: skip
            continue
        seen = True
        for i, side in enumerate(sides):
            assert side
            cost, (less, more) = side["cost_micro"], side["cost_range_micro"]
            if first(side) == (r.observed or {}).get("served"):
                less = more = cost
            for j, value in enumerate((less, cost, more)):
                sums[j][i] += value
    if not seen:
        return None
    return [
        {
            "output_percent": percent, "baseline_micro": before, "candidate_micro": after,
            "delta_micro": after - before,
            "delta_share": (after - before) / before if before else None,
        }
        for percent, (before, after) in zip((100 - by, 100, 100 + by), sums, strict=True)
    ]  # fmt: skip


def _costs(rows: list[Row], population: int, sampled: int) -> dict[str, Any]:
    both = [r for r in rows if first(r.baseline or {"ranked": []})
            and first(r.candidate or {"ranked": []})]  # fmt: skip
    pairs = [
        (r.baseline["cost_micro"], r.candidate["cost_micro"])
        for r in both
        if r.baseline and r.candidate
        and r.baseline["cost_micro"] is not None and r.candidate["cost_micro"] is not None
    ]  # fmt: skip
    before, after = sum(b for b, _ in pairs), sum(c for _, c in pairs)
    out: dict[str, Any] = {
        "matched": len(pairs),
        "without_tokens": len(both) - len(pairs),
        "bounded": sum(
            bool(r.baseline and r.candidate and (r.baseline["bound"] or r.candidate["bound"]))
            for r in both
        ),
        # None, not zero, where there is nothing to compare.
        "baseline_micro": before if pairs else None,
        "candidate_micro": after if pairs else None,
        "delta_micro": after - before if pairs else None,
        "delta_share": (after - before) / before if before else None,
        "window_delta_micro": None,
        "window_interval_micro": None,
    }
    if len(pairs) >= FEW and sampled:
        # A sampled request without a pair adds nothing to the difference.
        deltas = [c - b for b, c in pairs]
        mean = sum(deltas) / sampled
        out["window_delta_micro"] = round(mean * population)
        if sampled < population and len(pairs) >= ENOUGH:
            spread = sum((d - mean) ** 2 for d in deltas) + (sampled - len(deltas)) * mean**2
            error = math.sqrt(spread / (sampled - 1) / sampled * (1 - sampled / population))
            half = 1.96 * error * population
            out["window_interval_micro"] = [
                round(mean * population - half), round(mean * population + half)
            ]  # fmt: skip
    return out


def _budget(rows: list[Row], limit: int, population: int, sampled: int) -> dict[str, Any]:
    """When spending would reach a limit that starts with the window."""
    scale = population / sampled if sampled else 1.0
    out: dict[str, Any] = {"limit_micro": limit}
    for name in ("baseline", "candidate"):
        spent, reached, refused = 0.0, None, 0
        for r in rows:
            cost = getattr(r, name)["cost_micro"]
            if reached is not None:
                refused += first(getattr(r, name)) is not None
                continue
            if cost is not None and spent + cost * scale > limit:
                reached = r.at
                refused += 1
                continue
            spent += (cost or 0) * scale
        out[name] = {
            "reached_at": reached.isoformat() if reached else None,
            "refused": refused,
            "refused_share": _share(refused, len(rows)),
        }
    return out


def _latency(rows: list[Row]) -> dict[str, Any] | None:
    """What the first choices had measured when they were chosen. A tendency, not a promise."""
    pairs = [
        (r.baseline["latency_ms"], r.candidate["latency_ms"])
        for r in rows
        if r.baseline and r.candidate and r.baseline["ranked"] and r.candidate["ranked"]
        and r.baseline["samples"] >= MIN_SAMPLES and r.candidate["samples"] >= MIN_SAMPLES
        and r.baseline["latency_ms"] is not None and r.candidate["latency_ms"] is not None
    ]  # fmt: skip
    if len(pairs) < FEW:
        return None
    return {
        "requests": len(pairs),
        "baseline_ms": median(b for b, _ in pairs),
        "candidate_ms": median(c for _, c in pairs),
    }


def report(
    rows: Iterable[Row], *, population: int, scenario: dict[str, Any],
    baseline: dict[str, Any], candidate: dict[str, Any], budget_micro: int | None = None,
) -> dict[str, Any]:  # fmt: skip
    """`rows` in the order of their time."""
    everything = list(rows)
    sampled = len(everything)
    used = [r for r in everything if r.excluded is None and r.baseline and r.candidate]
    left_out = Counter(r.excluded for r in everything if r.excluded)
    unknown = Counter(fact for r in used for fact in r.unknown)

    table = Counter(
        (bool(r.baseline and r.baseline["ranked"]), bool(r.candidate and r.candidate["ranked"]))
        for r in used
    )
    lost = [r for r in used if r.baseline and r.candidate
            and r.baseline["ranked"] and not r.candidate["ranked"]]  # fmt: skip
    reasons = Counter(
        code for r in lost if r.candidate
        for code in {code for code, _ in r.candidate["excluded"].values()}
    )  # fmt: skip

    moves: dict[tuple[str | None, str | None], list[int]] = {}
    for r in used:
        assert r.baseline
        assert r.candidate
        pair = first(r.baseline), first(r.candidate)
        if pair[0] != pair[1]:
            moves.setdefault(pair, []).append(
                (r.candidate["cost_micro"] or 0) - (r.baseline["cost_micro"] or 0)
                if pair[0] and pair[1] else 0
            )  # fmt: skip
    changed = sum(len(v) for v in moves.values())

    # Whoever takes turns picks by what came before, which is not replayed.
    turns = baseline["strategy"] == "weighted_round_robin"
    decided = [r for r in used if r.observed and r.observed["decided"]]
    same = sum(bool(r.baseline and r.observed and first(r.baseline) == r.observed["decided"])
               for r in decided)  # fmt: skip
    n = len(used)
    return {
        "cohort": {
            "population": population,
            "sampled": sampled,
            "replayed": n,
            "excluded": [
                {"reason": k, "requests": v}
                for k, v in sorted(left_out.items(), key=lambda i: (-i[1], str(i[0])))
            ],
            "coverage": _share(n, sampled),
        },
        "confidence": "insufficient" if n < FEW else "low" if n < ENOUGH else "normal",
        "unknown": [
            {"fact": k, "requests": v}
            for k, v in sorted(unknown.items(), key=lambda i: (-i[1], i[0]))
        ],
        "observed": {
            "cost_micro": sum(r.observed["cost_micro"] for r in used if r.observed),
            "successful": sum(r.observed["status"] == "success" for r in used if r.observed),
            "fallbacks": sum(r.observed["fallbacks"] > 0 for r in used if r.observed),
        },
        "agreement": None if turns else {
            "compared": len(decided), "same": same, "share": _share(same, len(decided)),
        },
        "routable": {
            "both": table[True, True], "only_baseline": table[True, False],
            "only_candidate": table[False, True], "neither": table[False, False],
        },
        "lost": {
            "requests": len(lost),
            "share": _share(len(lost), n),
            "observed_micro": sum(r.observed["cost_micro"] for r in lost if r.observed),
            "reasons": [
                {"code": k, "requests": v, "capability": k in CAPABILITIES}
                for k, v in sorted(reasons.items(), key=lambda i: (-i[1], i[0]))
            ],
        },
        "cost": _costs(used, population, sampled),
        "sensitivity": _sensitivity(used, by) if (by := scenario.get("output_percent")) else None,
        "changed": {
            "requests": changed,
            "share": _share(changed, n),
            "moves": [
                {"from": a, "to": b, "requests": len(d), "delta_micro": sum(d) if a and b else None}
                for (a, b), d in sorted(
                    moves.items(), key=lambda i: (-len(i[1]), str(i[0][0]), str(i[0][1]))
                )
            ],
        },
        "baseline": _side(used, "baseline"),
        "candidate": _side(used, "candidate"),
        "latency": _latency(used),
        "budget": _budget(used, budget_micro, population, sampled) if budget_micro else None,
        "assumptions": _assumptions(scenario, baseline, candidate),
    }  # fmt: skip


def _assumptions(scenario: dict[str, Any], *policies: dict[str, Any]) -> list[str]:
    signals = {
        "recorded": "Health, errors and latency are those that each request recorded. A model that "
        "was not a candidate then counts as healthy and not measured.",
        "current": "Health, errors and latency are those of the moment the simulation started, "
        "for every request.",
        "neutral": "Every model counts as healthy and not measured.",
    }[scenario["signals"]]
    out = [
        "Another model is taken to use the same tokens as the one that answered. Models count and "
        "write differently, so costs are estimates.",
        "Costs are of the first choice at today's prices. Retries, fallbacks and answers from a "
        "cache are not modeled.",
        signals,
        "Guardrails, rate limits and quotas of deployments are not replayed.",
        "Nothing is said about the quality of answers: no model was called.",
    ]
    if any(p["strategy"] == "weighted_round_robin" for p in policies):
        out.append(
            "Weighted turns are replaced by a draw with the same chances, fixed by the seed."
        )
    if scenario.get("outages"):
        out.append(f"Taken to be down: {', '.join(scenario['outages'])}.")
    if scenario.get("price_percent"):
        listed = ", ".join(f"{m} at {p}%" for m, p in sorted(scenario["price_percent"].items()))
        out.append(f"Changed prices, for both policies: {listed}.")
    if by := scenario.get("output_percent"):
        out.append(
            f"{by}% shorter and longer answers are a scenario somebody chose. No model was "
            "observed to write that much less or more."
        )
    return out
