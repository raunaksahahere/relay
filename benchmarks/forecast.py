"""How good forecasts of spending are, and how often there is none.

    cd apps/api && uv run python ../../benchmarks/forecast.py

Made-up histories of many kinds, each cut at a random day. The forecast sees what came before the
cut, and is compared with the 14 days after it, which it never saw. `always` is the same arithmetic
without the rules that withhold a forecast, so the errors it avoids are not hidden: `withheld` is
how wrong those would have been. Nothing here comes from a real team.
"""

import json
import random
import statistics
import sys
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "api"))

from app.billing import forecast as f  # noqa: E402

AHEAD = 14
EACH = 300
DAY = 10_000_000  # ten dollars, in microdollars
Make = Callable[[random.Random, int], list[float]]


def noise(rng: random.Random, spread: float = 0.15) -> float:
    return max(0.0, rng.gauss(1, spread))


def steady(rng: random.Random, n: int) -> list[float]:
    return [noise(rng) for _ in range(n)]


def once(rng: random.Random, n: int) -> list[float]:
    out = [0.0] * n
    out[0] = 1.0
    return out


def rare(rng: random.Random, n: int) -> list[float]:
    return [0.0 if i % 10 else noise(rng) * 5 for i in range(n)]


def weekends(rng: random.Random, n: int) -> list[float]:
    quiet = rng.uniform(0, 0.5)
    return [noise(rng) * (quiet if i % 7 >= 5 else 1) for i in range(n)]


def weekly_job(rng: random.Random, n: int) -> list[float]:
    return [0.0 if i % 7 else 7 * noise(rng) for i in range(n)]


def seasonal(rng: random.Random, n: int) -> list[float]:
    """Each month starts high and ends low, by up to half."""
    depth = rng.uniform(0.2, 0.5)
    return [noise(rng) * (1 + depth * (1 - 2 * (i % 30) / 29)) for i in range(n)]


def spikes(rng: random.Random, n: int) -> list[float]:
    return [noise(rng) * (rng.uniform(5, 12) if rng.random() < 0.04 else 1) for _ in range(n)]


def grows(low: float, high: float) -> Make:
    def make(rng: random.Random, n: int) -> list[float]:
        rate = rng.uniform(low, high)
        return [noise(rng) * (1 + rate) ** i for i in range(n)]

    return make


def jump(low: float, high: float, quarters: bool = False) -> Make:
    """Another level from a random day on, which can be after the cut too."""

    def make(rng: random.Random, n: int) -> list[float]:
        at, to = rng.randrange(7, n), rng.uniform(low, high)
        to = 1 / to if rng.random() < 0.5 else to
        return [noise(rng) * (to if i >= at else 1) for i in range(n)]

    return make


def bursts(rng: random.Random, n: int) -> list[float]:
    """Projects that run for some days and stop."""
    out, on = [], False
    for _ in range(n):
        on = rng.random() < (0.75 if on else 0.2)
        out.append(rng.lognormvariate(0, 1) if on else 0.0)
    return out


KINDS: dict[str, Make] = {
    "no spending": lambda rng, n: [0.0] * n,
    "one active day": once,
    "one charge every ten days": rare,
    "steady": steady,
    "quiet weekends": weekends,
    "one job a week": weekly_job,
    "monthly season": seasonal,
    "spikes": spikes,
    "gradual growth (0.5-2% a day)": grows(0.005, 0.02),
    "rapid growth (5-15% a day)": grows(0.05, 0.15),
    "abrupt change (x3-x8, or as much less)": jump(3, 8),
    "price change (x1.25-x2, or as much less)": jump(1.25, 2),
    "bursts": bursts,
    "steady, up to all charges unknown": steady,
}


def share(part: float, whole: float) -> float | None:
    return round(part / whole, 3) if whole else None


def errors(rows: list[tuple[int, int]]) -> dict[str, object]:
    """Of the total of the 14 days: forecast and real."""
    if not rows:
        return {"forecasts": 0}
    miss = [abs(a - b) for a, b in rows]
    relative = [abs(a - b) / b for a, b in rows if b >= DAY]  # a share of cents says nothing
    return {
        "forecasts": len(rows),
        "mae_usd": round(statistics.fmean(miss) / 1e6, 2),
        "wape": share(sum(miss), sum(b for _, b in rows)),
        "median_relative": round(statistics.median(relative), 3) if relative else None,
        "off_by_more_than_half": share(sum(r > 0.5 for r in relative), len(relative)),
    }


def main() -> None:
    kinds = {}
    everything: dict[str, list[tuple[int, int]]] = {"given": [], "withheld": []}
    for name, make in KINDS.items():
        rng = random.Random(f"0.6.0 second {name}")
        given, withheld, why, inside, ranged = [], [], Counter(), 0, 0
        for _ in range(EACH):
            cut = rng.randrange(3, 121)
            days = [round(DAY * v) for v in make(rng, cut + AHEAD)]
            # A history starts with its first charge.
            before = days[:cut]
            while before and not before[0]:
                before.pop(0)
            real = sum(days[cut:])
            unknown = rng.random() if "unknown" in name else 0.0
            found = f.outlook(before, 0, AHEAD, unknown)
            if isinstance(found, str):
                why[found] += 1
                if len(before) >= f.WEEK:  # what there was before these rules
                    used = f.choose(before, AHEAD)
                    assert used
                    withheld.append((sum(f.project(before, AHEAD, used.method)), real))
                continue
            total = sum(found.days)
            given.append((total, real))
            if found.basis == "past_errors":
                ranged += 1
                inside += total * found.low <= real <= total * found.high
        kinds[name] = {
            "histories": EACH,
            "coverage": share(len(given), EACH),
            "withheld_because": dict(why.most_common()),
            "given": errors(given),
            "withheld": errors(withheld),
            "range": {"with_range": ranged, "real_inside": share(inside, ranged)},
        }
        everything["given"] += given
        everything["withheld"] += withheld
    out = {
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "days_ahead": AHEAD,
        "rules": {k: getattr(f, k) for k in (
            "LEAST_DAYS", "LEAST_ACTIVE", "OFTEN", "MOST_ERROR", "MOST_UNKNOWN", "LEVEL")},
        "note": "Made-up histories; random cut between day 3 and 120; the 14 days after it are "
                "the holdout. The mix of kinds is arbitrary, so the totals describe no real team",
        "all": {"given": errors(everything["given"]), "withheld": errors(everything["withheld"]),
                "always": errors(everything["given"] + everything["withheld"]),
                "coverage": share(len(everything["given"]), EACH * len(KINDS))},
        "kinds": kinds,
    }  # fmt: skip
    file = ROOT / "benchmarks" / "results" / "v0.6.0" / "forecast.json"
    file.write_text(json.dumps(out, indent=2) + "\n")
    print(
        f"{'':42}{'given':>7}{'WAPE':>7}{'MAE $':>8}{'>50%':>6}{'range':>7} |{'withheld WAPE':>14}"
    )
    for name, k in [*kinds.items(), ("all", {**out["all"], "range": {"real_inside": None}})]:
        g, w = k["given"], k["withheld"]
        print(f"{name:42}{k['coverage']:7}{g.get('wape')!s:>7}{g.get('mae_usd')!s:>8}"
              f"{g.get('off_by_more_than_half')!s:>6}{k['range']['real_inside']!s:>7} |"
              f"{w.get('wape')!s:>14}  {k.get('withheld_because', '')}")  # fmt: skip


if __name__ == "__main__":
    main()
