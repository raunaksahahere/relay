#!/usr/bin/env python3
"""What the features of 0.6.0 cost, each alone: caches, embeddings, simulations and cost reports.

One isolated stack of this checkout, as compare.py starts it. Every provider is simulated and
takes 50 ms, also the one that embeds.

    python3 benchmarks/insights.py [--reps 5] [--seconds 4]

Writes results/<version>/insights.json.
"""

import argparse
import base64
import json
import os
import secrets
import statistics
import threading
import time
from datetime import UTC, datetime

import compare
import run
from compare import HERE, chat, summary, version_of

ASK = {"temperature": 0, "max_tokens": 300}
LOOK = {**ASK, "relay": {"semantic_cache": True}}
OTHER = {**LOOK, "messages": [{"role": "user", "content": "What does the word VARIES mean?"}]}
PLAIN = {**ASK, "relay": {}}
ONE = {"model": "openai-sim/sim-embed-words", "input": ["What does a gateway do?"]}
# name: (request, team, clients), and what the semantic cache has to say.
CASES = {
    "no cache": ((chat("relay/auto", **PLAIN), "plain", 50), None),
    "exact cache, hit": ((chat("relay/auto", **PLAIN), "exact", 50), None),
    "semantic cache, hit": ((chat("relay/auto", **LOOK), "semantic", 50), "hit"),
    "semantic cache, miss against 128 answers": ((chat("relay/auto", **OTHER), "semantic", 50), "miss|abstain"),
    "semantic cache, observing a match": ((chat("relay/fast", **LOOK), "semantic", 50), "would_hit"),
    "embedding of one question": ((ONE, "plain", 50), None),
}
# Runs in the API container: signs in as the team and calls the dashboard as a browser would.
CALL = """
import json, time, httpx
with httpx.Client(base_url="http://127.0.0.1:8000", timeout=120) as http:
    http.headers["Authorization"] = "Bearer KEY"
    r = http.request(METHOD, PATH, json=BODY)
    start = time.perf_counter(); r = http.request(METHOD, PATH, json=BODY) if METHOD == "GET" else r
    print(json.dumps({"status": r.status_code, "ms": round((time.perf_counter() - start) * 1000, 1),
                      "body": r.json() if r.content else None}))
"""


def call(v: compare.Version, key: str, method: str, path: str, body: object = None) -> dict:
    code = f"KEY, METHOD, PATH, BODY = {key!r}, {method!r}, {path!r}, {body!r}" + CALL.replace(
        '"Bearer KEY"', '"Bearer " + KEY'
    )
    out = json.loads(run.sh([*v.compose, "exec", "-T", "api", "python", "-"], code))
    if out["status"] >= 400:
        raise SystemExit(f"{method} {path}: {out}")
    return out


def simulate(v: compare.Version, key: str, days: int = 1) -> dict:
    """One simulation over as many requests as it takes, start to report."""
    start = time.perf_counter()
    made = call(v, key, "POST", "/api/client/simulations",
                {"strategy": "lowest_cost", "days": days, "sample": 5000})["body"]  # fmt: skip
    while True:
        found = call(v, key, "GET", f"/api/client/simulations/{made['id']}")["body"]
        if found["status"] not in ("queued", "running"):
            break
        time.sleep(0.3)
    if found["status"] != "completed":
        raise SystemExit(str(found))
    began, ended = (datetime.fromisoformat(found[k]) for k in ("started_at", "finished_at"))
    return {"requests": found["report"]["cohort"]["sampled"], "work_s": round((ended - began).total_seconds(), 2),
            "with_waiting_s": round(time.perf_counter() - start, 2)}  # fmt: skip


def attempt(v: compare.Version, key: str) -> dict | str:
    """A thread keeps its errors to itself."""
    try:
        return simulate(v, key)
    except (SystemExit, Exception) as e:
        return f"simulation: {e!r}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=4)
    parser.add_argument("--reps", type=int, default=5)
    args = parser.parse_args()
    os.environ |= {
        "BENCH_DIR": str(HERE), "BENCH_PASSWORD": secrets.token_hex(16),
        "BENCH_SECRET": secrets.token_hex(32),
        "BENCH_FERNET": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        "BENCH_INTERNAL": secrets.token_hex(32), "BENCH_GATEWAY_PASSWORD": secrets.token_hex(16),
        "BENCH_WORKERS": "1",
    }  # fmt: skip
    run.engine = "rust"
    v = compare.Version("new", HERE.parent)
    v.setup = "insights"
    runs: dict = {n: [] for n in CASES}
    beside: dict = {"alone": [], "beside a simulation": []}
    sims: list = []
    try:
        v.start()
        run.sh([*v.compose, "exec", "-d", "api", "python", "-m", "app.workers.main"])
        compare.measure(v, "warm-up (discarded)", CASES["no cache"][0], 6)
        for _ in range(args.reps):
            for name, (case, expect) in CASES.items():
                runs[name].append(compare.measure(v, name, case, args.seconds, expect=expect))
        # A key that may start simulations. The alternative ranks by price instead of balance.
        key = v.keys["simulate"]["key"]
        for rep in range(args.reps):
            case = CASES["no cache"][0]
            for name in ("alone", "beside a simulation") if rep % 2 == 0 else ("beside a simulation", "alone"):
                worker = threading.Thread(target=lambda: sims.append(attempt(v, key)))
                if name != "alone":
                    worker.start()
                    time.sleep(1)
                beside[name].append(compare.measure(v, f"inference {name}", case, args.seconds))
                if name != "alone":
                    worker.join()
                    if isinstance(sims[-1], str):
                        raise SystemExit(sims[-1])
        rows = [int(run.sql(f"select count(*) from {t} where team_id = '{v.keys['plain']['team']}'")[0])
                for t in ("gateway_requests", "usage_ledger")]  # fmt: skip
        pages = {p: statistics.median(call(v, key, "GET", p)["ms"] for _ in range(5)) for p in (
            "/api/client/costs?range=30d&by=model", "/api/client/costs?range=30d&by=session",
            "/api/client/forecast", "/api/client/semantic-caches?days=30")}  # fmt: skip
    finally:
        v.stop()
    out = {
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"), "machine": run.machine(),
        "seconds_per_run": args.seconds, "repetitions": args.reps, "provider_ms": run.PROVIDER_MS,
        "workloads": {n: summary(r) for n, r in runs.items()},
        "inference": {n: summary(r) for n, r in beside.items()}, "simulations": sims,
        "reports_ms": {"requests": rows[0], "ledger_entries": rows[1], **pages},
    }  # fmt: skip
    file = HERE / "results" / version_of(HERE.parent) / "insights.json"
    file.write_text(json.dumps(out, indent=2) + "\n")
    print(json.dumps({k: out[k] for k in ("simulations", "reports_ms")}, indent=1))


if __name__ == "__main__":
    main()
