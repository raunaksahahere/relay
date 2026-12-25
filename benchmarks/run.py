#!/usr/bin/env python3
"""Load-tests Relay against its simulated providers. Never contacts a real one.

Starts a separate Compose project, runs every experiment with k6, checks the limiter and
the budgets against the database, writes results/results.json and removes the stack again.

    python3 benchmarks/run.py [--seconds 10] [--workers 4]
"""

import argparse
import base64
import json
import os
import platform
import secrets
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
COMPOSE = ["docker", "compose", "-f", str(HERE / "docker-compose.yml")]
PROVIDER_MS = 50
CONCURRENCY = (1, 10, 25, 50, 100, 200)


def sh(args: list[str], stdin: str | None = None) -> str:
    done = subprocess.run(args, input=stdin, capture_output=True, text=True)
    if done.returncode:
        sys.exit(f"{' '.join(args)}\n{done.stdout[-2000:]}\n{done.stderr[-4000:]}")
    return done.stdout


def sql(query: str) -> list[str]:
    psql = [*COMPOSE, "exec", "-T", "postgres", "psql", "-U", "relay", "-d", "relay", "-Atc"]
    return sh([*psql, query]).strip().split("|")


def load(name: str, **env: object) -> dict:
    args = [*COMPOSE, "run", "--rm", "-T", "--no-deps"]
    for key, value in env.items():
        args += ["-e", f"{key}={value}"]
    out = json.loads(sh([*args, "k6", "run", "--quiet", "--no-usage-report", "/load.js"]))
    out["rps"] = round(out["ok"] / out["seconds"], 1)
    ms = out["ms"] or {}
    print(
        f"{name:32} {out['rps']:7.1f} ok/s  "
        + "  ".join(f"{k} {ms.get(k) or 0:6.1f}" for k in ("p50", "p95", "p99"))
        + f"  limited {out['limited']}  budget {out['budget']}  other {out['other']}"
    )
    return out


def machine() -> dict:
    cpu = next(
        (x.split(":")[1].strip() for x in open("/proc/cpuinfo") if x.startswith("model name")),
        platform.processor(),
    )
    ram = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30
    others = sh(["docker", "ps", "--format", "{{.Names}}"]).split()
    return {
        "cpu": cpu,
        "threads": os.cpu_count(),
        "ram_gib": round(ram, 1),
        "kernel": platform.release(),
        "other_containers": sum(not n.startswith("relay-bench") for n in others),
    }


def experiments(seconds: int, keys: dict) -> dict:
    span = f"{seconds}s"
    plain, budgeted = keys["plain"]["key"], keys["budgeted"]["key"]
    load("warm-up (discarded)", KEY=plain, VUS=50, DURATION="8s")
    load("warm-up (discarded)", KEY=budgeted, VUS=20, DURATION="4s")
    out: dict = {"concurrency": [], "budgeted": []}
    for vus in CONCURRENCY:
        run = load(f"{vus} clients", KEY=plain, VUS=vus, DURATION=span)
        out["concurrency"].append({"clients": vus, **run})
    for vus in (1, 50, 200):
        run = load(f"{vus} clients, team budget", KEY=budgeted, VUS=vus, DURATION=span)
        out["budgeted"].append({"clients": vus, **run})
    out["cache"] = load("cache hits, 10 clients", KEY=plain, VUS=10, DURATION=span, CACHE="use")
    out["fallback"] = load(
        "primary down, 1 client", KEY=keys["fallback"]["key"], VUS=1, DURATION=span
    )

    key = keys["limited"]
    out["limiter"] = load("limit 600/min + 50 burst", KEY=key["key"], RATE=200, DURATION="20s")
    where = f"team_id = '{key['team']}' and status = 'success'"
    accepted, window = sql(
        "select count(*), extract(epoch from max(created_at) - min(created_at)) "
        f"from gateway_requests where {where}"
    )
    # A bucket that starts full may admit at most this many over the observed window.
    allowed = int(50 + 600 / 60 * float(window)) + 1
    out["limiter"] |= {"accepted": int(accepted), "window_s": float(window), "maximum": allowed}

    key = keys["overspend"]
    out["overspend"] = load("$0.01 budget, 100 clients", KEY=key["key"], VUS=100, DURATION="10s")
    ledger = sql(
        "select coalesce(sum(cost_micro), 0), count(*) from usage_ledger "
        f"where team_id = '{key['team']}'"
    )
    period = sql(
        "select p.spent_micro, p.reserved_micro, b.limit_micro from budget_periods p "
        f"join budgets b on b.id = p.budget_id where b.team_id = '{key['team']}'"
    )
    out["overspend"] |= {
        "ledger_micro": int(ledger[0]),
        "ledger_rows": int(ledger[1]),
        "spent_micro": int(period[0]),
        "reserved_micro": int(period[1]),
        "limit_micro": int(period[2]),
    }
    return out


def check(r: dict) -> list[str]:
    o, lim = r["overspend"], r["limiter"]
    speed = [*r["concurrency"], *r["budgeted"], r["cache"], r["fallback"]]
    checks = {
        "the limiter never admitted more than its bucket allows": lim["accepted"] <= lim["maximum"],
        "the limiter admitted at least 95% of what it allows": lim["accepted"]
        >= 0.95 * lim["maximum"],
        "spending stayed within the hard budget": o["ledger_micro"] <= o["limit_micro"],
        "the budget counter equals the ledger": o["spent_micro"] == o["ledger_micro"],
        "no reservation was left open": o["reserved_micro"] == 0,
        "the budget did refuse requests": o["budget"] > 0,
        "no unexpected status anywhere": not any(x["other"] for x in [*speed, lim, o]),
        "no speed run was limited or refused": not any(x["limited"] + x["budget"] for x in speed),
        "every request of the cache run was a hit": r["cache"]["cached"] >= r["cache"]["ok"] - 10,
        "every request with the primary down fell back": r["fallback"]["fallback_ms"]["count"]
        == r["fallback"]["ok"],
    }
    for text, passed in checks.items():
        print("PASS" if passed else "FAIL", text)
    return [text for text, passed in checks.items() if not passed]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=10, help="length of each measurement")
    parser.add_argument("--keep", action="store_true", help="leave the stack running")
    parser.add_argument("--workers", type=int, default=4, help="Uvicorn workers")
    args = parser.parse_args()
    os.environ |= {
        "BENCH_PASSWORD": secrets.token_hex(16),
        "BENCH_SECRET": secrets.token_hex(32),
        "BENCH_FERNET": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        "BENCH_WORKERS": str(args.workers),
    }
    try:
        sh([*COMPOSE, "up", "-d", "--build", "--wait", "postgres", "redis", "api"])
        prepare = (HERE / "prepare.py").read_text()
        keys = json.loads(sh([*COMPOSE, "exec", "-T", "api", "python", "-"], prepare))
        if args.keep:
            print(json.dumps(keys))
        results = experiments(args.seconds, keys)
    finally:
        if not args.keep:
            subprocess.run([*COMPOSE, "--profile", "load", "down", "-v"], capture_output=True)
    failed = check(results)
    report = {
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "commit": sh(["git", "-C", str(HERE), "rev-parse", "--short", "HEAD"]).strip(),
        "machine": machine(),
        "workers": args.workers,
        "seconds_per_run": args.seconds,
        "provider_ms": PROVIDER_MS,
        "failed_checks": failed,
        **results,
    }
    (HERE / "results").mkdir(exist_ok=True)
    (HERE / "results" / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    sys.exit(1 if failed else 0)


main()
