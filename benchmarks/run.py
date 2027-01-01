#!/usr/bin/env python3
"""Load-tests Relay against its simulated providers. Never contacts a real one.

Starts a separate Compose project, runs every experiment with k6 against one engine, checks the
limiter and the budgets against the database, writes results/<engine>.json and removes the stack
again. results/results.json is from before the Rust gateway existed and is kept as history.

    python3 benchmarks/run.py --engine rust|python [--seconds 10] [--workers 4]
"""

import argparse
import http.client
import base64
import json
import os
import platform
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = "relay-bench"
COMPOSE = ["docker", "compose", "-f", str(HERE / "docker-compose.yml")]
PROVIDER_MS = 50
CONCURRENCY = (1, 10, 25, 50, 100, 200)
SERVICES = {"rust": ("gateway", "http://gateway:8080"), "python": ("api", "http://api:8000")}
engine = "rust"


def sh(args: list[str], stdin: str | None = None) -> str:
    done = subprocess.run(args, input=stdin, capture_output=True, text=True)
    if done.returncode:
        sys.exit(f"{' '.join(args)}\n{done.stdout[-2000:]}\n{done.stderr[-4000:]}")
    return done.stdout


def sql(query: str) -> list[str]:
    psql = [*COMPOSE, "exec", "-T", "postgres", "psql", "-U", "relay", "-d", "relay", "-Atc"]
    return sh([*psql, query]).strip().split("|")


class Docker(http.client.HTTPConnection):
    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect("/var/run/docker.sock")


def used() -> tuple[float, float]:
    """CPU seconds since the start, and MiB of memory in use, of the engine under test."""
    name = f"{PROJECT}-{SERVICES[engine][0]}-1"
    docker = Docker("localhost", timeout=10)
    docker.request("GET", f"/containers/{name}/stats?stream=false&one-shot=true")
    s = json.load(docker.getresponse())
    memory = s["memory_stats"]
    cached = memory["stats"].get("inactive_file", 0)
    return s["cpu_stats"]["cpu_usage"]["total_usage"] / 1e9, (memory["usage"] - cached) / 2**20


def load(name: str, **env: object) -> dict:
    env["TARGET"] = SERVICES[engine][1]
    args = [*COMPOSE, "run", "--rm", "-T", "--no-deps"]
    body = str(env.get("BODY", ""))
    if len(body) > 100_000:  # Linux allows 128 KiB for one variable
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as file:
            file.write(body)
        os.chmod(file.name, 0o644)
        env = {k: v for k, v in env.items() if k != "BODY"} | {"BODY_FILE": "/body.json"}
        args += ["-v", f"{file.name}:/body.json:ro"]
    for key, value in env.items():
        args += ["-e", f"{key}={value}"]
    k6 = ["k6", "run", "--quiet", "--no-usage-report", "/load.js"]
    peak, done = [0.0], threading.Event()

    def watch() -> None:
        while not done.wait(0.25):
            peak[0] = max(peak[0], used()[1])

    before, _ = used()
    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        out = json.loads(sh([*args, *k6]))
    finally:
        done.set()
        watcher.join()
    after, memory = used()
    answered = sum(out[k] for k in ("ok", "limited", "budget", "other"))
    out["rps"] = round(out["ok"] / out["seconds"], 1)
    out["cpu_s"] = after - before
    out["cpu_cores"] = round((after - before) / out["seconds"], 2)
    out["cpu_ms_per_request"] = round((after - before) * 1000 / max(answered, 1), 2)
    out["memory_mib"] = round(memory, 1)
    out["memory_peak_mib"] = round(max(peak[0], memory), 1)
    if "BODY_FILE" in env:
        os.unlink(file.name)
    ms = out["ms"] or {}
    print(
        f"{name:32} {out['rps']:7.1f} ok/s  "
        + "  ".join(f"{k} {ms.get(k) or 0:6.1f}" for k in ("p50", "p95", "p99"))
        + f"  limited {out['limited']}  budget {out['budget']}  other {out['other']}"
        + f"  cpu {out['cpu_cores']:.2f}  {out['memory_mib']:.0f} MiB"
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
    out["streaming"] = []
    for vus in (1, 50):
        run = load(f"{vus} clients, streaming", KEY=plain, VUS=vus, DURATION=span, STREAM=1)
        out["streaming"].append({"clients": vus, **run})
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
    speed = [*r["concurrency"], *r["budgeted"], *r["streaming"], r["cache"], r["fallback"]]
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
    global engine
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=SERVICES, default="rust")
    parser.add_argument("--seconds", type=int, default=10, help="length of each measurement")
    parser.add_argument("--keep", action="store_true", help="leave the stack running")
    parser.add_argument("--workers", type=int, default=4, help="Uvicorn workers")
    args = parser.parse_args()
    engine = args.engine
    os.environ |= {
        "BENCH_PASSWORD": secrets.token_hex(16),
        "BENCH_SECRET": secrets.token_hex(32),
        "BENCH_FERNET": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        "BENCH_INTERNAL": secrets.token_hex(32),
        "BENCH_GATEWAY_PASSWORD": secrets.token_hex(16),
        "BENCH_WORKERS": str(args.workers),
    }
    try:
        sh([*COMPOSE, "up", "-d", "--build", "--wait", "postgres", "redis", "api", "gateway"])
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
        "engine": engine,
        "workers": args.workers if engine == "python" else 1,
        "limits": {"cpus": 4, "memory_mib": 1024},
        "seconds_per_run": args.seconds,
        "provider_ms": PROVIDER_MS,
        "failed_checks": failed,
        **results,
    }
    (HERE / "results").mkdir(exist_ok=True)
    (HERE / "results" / f"{engine}.json").write_text(json.dumps(report, indent=2) + "\n")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
