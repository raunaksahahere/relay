#!/usr/bin/env python3
"""Whether two versions need different processor time per request, and how sure that is.

The older version runs twice under two names. What those two differ by is the noise of this
method, and a difference between versions that is no larger says nothing. Requests arrive at a
fixed rate far below what either version can take, so neither queues nor is starved, and the
order changes with every repetition.

    python3 benchmarks/ab.py --old <source of the older version> [--reps 12] [--seconds 4]

Writes results/<version>/cpu.json.
"""

import argparse
import base64
import json
import os
import random
import secrets
import statistics
from datetime import UTC, datetime
from pathlib import Path

import compare
import run
from compare import HERE, SIM, Version, chat, version_of

# name: (request, requests a second)
CASES = {
    "text": (chat(SIM), 400),
    "stream": (chat(SIM, stream=True), 250),
    "stream over HTTP": (chat("openai/bench", stream=True), 250),
}


class Disturbed(Exception):
    """The machine was too busy for the rate that was asked for."""


def once(v: Version, name: str, seconds: int) -> float:
    v.use()
    body, rate = CASES[name]
    env: dict = {"KEY": v.keys["plain"]["key"], "RATE": rate, "DURATION": f"{seconds}s",
                 "BODY": json.dumps(body, separators=(",", ":"))}  # fmt: skip
    if body.get("stream"):
        env["STREAM"] = 1
    out = run.load(f"{v.tag:5}{name}", **env)
    asked = rate * seconds
    if out["limited"] + out["budget"] + out["other"]:
        raise SystemExit(f"{v.tag} {name}: requests failed: {out}")
    if out["ok"] < 0.95 * asked:
        raise Disturbed
    return out["cpu_s"] * 1000 / out["ok"]


def difference(a: list[float], b: list[float]) -> dict:
    """Of runs that belong together: the median of b / a - 1, with a bootstrap interval."""
    ratios = [y / x - 1 for x, y in zip(a, b, strict=True)]
    rng = random.Random(1)
    draws = sorted(statistics.median(rng.choices(ratios, k=len(ratios))) for _ in range(5000))
    return {"median": round(statistics.median(ratios), 4),
            "interval_95": [round(draws[125], 4), round(draws[4874], 4)]}  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old", type=Path, required=True)
    parser.add_argument("--middle", type=Path, help="source of a version in between")
    parser.add_argument("--reps", type=int, default=12)
    parser.add_argument("--seconds", type=int, default=4)
    parser.add_argument("--out", default="cpu.json")
    args = parser.parse_args()
    os.environ |= {
        "BENCH_DIR": str(HERE), "BENCH_PASSWORD": secrets.token_hex(16),
        "BENCH_SECRET": secrets.token_hex(32),
        "BENCH_FERNET": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        "BENCH_INTERNAL": secrets.token_hex(32), "BENCH_GATEWAY_PASSWORD": secrets.token_hex(16),
        "BENCH_WORKERS": "1",
        # Only the gateway's own processor time is asked about. Waiting for a busy disk adds noise.
        "BENCH_COMMIT": "off",
    }  # fmt: skip
    run.engine = "rust"
    old, new = args.old.resolve(), HERE.parent
    versions = [Version("old", old), Version("same", old), Version("new", new)]
    if args.middle:
        versions.append(Version("middle", args.middle.resolve()))
    for v in versions:
        v.setup = False  # the same teams in all of them
    runs: dict = {n: {v.tag: [] for v in versions} for n in CASES}
    repeated = dict.fromkeys(CASES, 0)
    try:
        for v in versions:
            v.start()
        for v in versions:
            compare.measure(v, "warm-up (discarded)", compare.MATCHED["text x50"], 5)
        for rep in range(args.reps):
            at = rep % len(versions)
            turn = versions[at:] + versions[:at]
            for name in CASES:
                # If one version was starved, all of them run again: leaving out only the one
                # would favour it.
                while True:
                    try:
                        found = {v.tag: once(v, name, args.seconds)
                                 for v in (turn if rep % 2 else turn[::-1])}  # fmt: skip
                        break
                    except Disturbed:
                        repeated[name] += 1
                        print(f"{name}: too busy, round repeated")
                        if sum(repeated.values()) > 2 * args.reps:
                            raise SystemExit("the machine is too busy to measure") from None
                for tag, ms in found.items():
                    runs[name][tag].append(ms)
    finally:
        for v in versions:
            v.stop()
    out = {
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"), "machine": run.machine(),
        "old": version_of(old), "new": version_of(new),
        "middle": "0.6.0 before chunks were written in parts" if args.middle else None, "repetitions": args.reps,
        "seconds_per_run": args.seconds,
        "note": "Processor milliseconds of the gateway per request at a fixed rate. noise: the "
                "older version against itself. PostgreSQL did not wait for the disk",
        "cases": {
            n: {
                "requests_per_second": CASES[n][1],
                "rounds_repeated": repeated[n],
                "old_ms": round(statistics.median(r["old"]), 3),
                "new_ms": round(statistics.median(r["new"]), 3),
                "noise": difference(r["old"], r["same"]),
                "change": difference(r["old"], r["new"]),
                "change_from_both": difference(
                    [(a + b) / 2 for a, b in zip(r["old"], r["same"], strict=True)], r["new"]),
                **({"middle_ms": round(statistics.median(r["middle"]), 3),
                    "old_to_middle": difference(
                        [(a + b) / 2 for a, b in zip(r["old"], r["same"], strict=True)],
                        r["middle"]),
                    "middle_to_new": difference(r["middle"], r["new"])} if args.middle else {}),
                "every_run_ms": {t: [round(x, 3) for x in v] for t, v in r.items()},
            }
            for n, r in runs.items()
        },
    }  # fmt: skip
    file = HERE / "results" / version_of(new) / args.out
    file.write_text(json.dumps(out, indent=1) + "\n")
    for n, c in out["cases"].items():
        print(n, {k: v for k, v in c.items() if k != "every_run_ms"})


if __name__ == "__main__":
    main()
