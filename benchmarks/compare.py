#!/usr/bin/env python3
"""Compares the Rust gateway of this checkout with an earlier version, side by side.

Both versions run at once as separate Compose projects with the same limits, secrets and local
fixture providers. The load alternates between them, so a slow moment of the machine hits both,
and only one is loaded at a time. Never contacts a real provider.

    git worktree add /tmp/relay-old v0.2.0     # or any checkout of the older version
    python3 benchmarks/compare.py --old /tmp/relay-old [--reps 5] [--seconds 6]

Writes results/v0.3.0/compare.json and new-in-0.3.json.
"""

import argparse
import base64
import json
import os
import secrets
import statistics
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import run
import workloads

HERE = run.HERE
OUT = HERE / "results" / "v0.3.0"


def chat(model: str, **extra: object) -> dict:
    return workloads.chat(**extra) | {"model": model, "max_tokens": 200}


TOOL = [workloads.tool("weather")]
SIM = "openai-sim/sim-gpt-small"
# name: (request, team, clients). The same in both versions.
MATCHED = {
    "text x1": (chat(SIM), "plain", 1),
    "text x50": (chat(SIM), "plain", 50),
    "text x200": (chat(SIM), "plain", 200),
    "stream x50": (chat(SIM, stream=True), "plain", 50),
    "tools x50": (chat(SIM, tools=TOOL), "plain", 50),
    "json schema x50": (chat(SIM, response_format=workloads.schema(4)), "plain", 50),
    "embeddings, 64 inputs x10": (workloads.embeddings(64), "plain", 10),
    "failover on every request x50": (chat("relay/auto"), "fallback", 50),
    "OpenAI over HTTP x50": (chat("openai/bench"), "plain", 50),
    "OpenAI over HTTP, stream x50": (chat("openai/bench", stream=True), "plain", 50),
    "Anthropic over HTTP x50": (chat("anthropic/bench"), "plain", 50),
    "Ollama over HTTP x50": (chat("ollama/bench"), "plain", 50),
}  # fmt: skip
NEW = {
    "OpenAI-compatible x50": (chat("compatible/bench"), "new", 50),
    "OpenAI-compatible, stream x50": (chat("compatible/bench", stream=True), "new", 50),
    "OpenAI-compatible, tools x50": (chat("compatible/bench", tools=TOOL), "new", 50),
    "Gemini x50": (chat("gemini/bench"), "new", 50),
    "Gemini, stream x50": (chat("gemini/bench", stream=True), "new", 50),
    "policy of 1 model x50": (chat("relay/of-1"), "new", 50),
    "policy of 10 models x50": (chat("relay/of-10"), "new", 50),
    "policy of 50 models x50": (chat("relay/of-50"), "new", 50),
}


class Version:
    def __init__(self, tag: str, root: Path) -> None:
        self.tag, self.root = tag, root
        self.project = f"relay-bench-{tag}"
        self.compose = ["docker", "compose", "-p", self.project,
                        "-f", str(root / "benchmarks" / "docker-compose.yml"),
                        "-f", str(HERE / "compare.yml")]  # fmt: skip
        self.keys: dict = {}

    def use(self) -> None:
        run.PROJECT, run.COMPOSE = self.project, self.compose
        os.environ["BENCH_TAG"] = self.tag

    def start(self, setup: str | None = None) -> None:
        self.use()
        run.sh([*self.compose, "build", "migrate", "api", "gateway"])
        services = ["postgres", "redis", "api", "gateway", "ollama"]
        run.sh([*self.compose, "up", "-d", "--wait", *services])
        run.sql("create extension if not exists pg_stat_statements")
        prepare = (self.root / "benchmarks" / "prepare.py").read_text()
        setup = setup or (HERE / "compare_setup.py").read_text()
        code = prepare.replace("asyncio.run(main())", f"NEW = {self.tag == 'new'}\n{setup}")
        self.keys = json.loads(
            run.sh([*self.compose, "exec", "-T", "api", "python", "-"], code).splitlines()[-1]
        )

    def stop(self) -> None:
        self.use()
        subprocess.run([*self.compose, "--profile", "load", "down", "-v"], capture_output=True)


def measure(version: Version, name: str, case: tuple[dict, str, int], seconds: int) -> dict:
    body, team, clients = case
    version.use()
    env: dict = {"KEY": version.keys[team]["key"], "VUS": clients, "DURATION": f"{seconds}s",
                 "BODY": json.dumps(body, separators=(",", ":"))}  # fmt: skip
    if "input" in body:
        env["ROUTE"] = "/v1/embeddings"
    if body.get("stream"):
        env["STREAM"] = 1
    since = run.sql("select now()")[0]
    run.sql("select pg_stat_statements_reset()")
    out = run.load(f"{version.tag:4}{name}", **env)
    total = sum(out[k] for k in ("ok", "limited", "budget", "other"))
    out["error_rate"] = round((total - out["ok"]) / max(total, 1), 5)
    out["overhead_ms"] = workloads.overhead(version.keys[team]["team"], since)
    calls, time = run.sql(
        "select coalesce(sum(calls), 0), coalesce(sum(total_exec_time), 0) "
        "from pg_stat_statements where query !~* 'pg_stat_statements'"
    )
    out["db_ms_per_request"] = float(time) / max(total, 1)
    out["db_statements_per_request"] = float(calls) / max(total, 1)
    return out


def summary(runs: list[dict]) -> dict:
    out = workloads.summary(runs)
    for key in ("db_ms_per_request", "db_statements_per_request"):
        values = [r[key] for r in runs]
        out[key] = {"median": round(statistics.median(values), 3),
                    "min": round(min(values), 3), "max": round(max(values), 3)}  # fmt: skip
    return out


def concurrent_comparison(version: Version, seconds: int) -> dict:
    """Four models at once, as the Compare page asks them: four loads side by side."""
    names = ("OpenAI-compatible, stream x50", "Gemini, stream x50")
    models = [NEW[n][0] | {"model": m} for n, m in
              ((names[0], "compatible/bench"), (names[1], "gemini/bench"),
               (names[0], "many-0/m0"), (names[0], "many-1/m1"))]  # fmt: skip
    version.use()
    with ThreadPoolExecutor(4) as pool:
        jobs = [
            pool.submit(run.load, f"compare {body['model']}", KEY=version.keys["new"]["key"],
                        VUS=1, DURATION=f"{seconds}s", BODY=json.dumps(body), STREAM=1)
            for body in models
        ]  # fmt: skip
        results = [j.result() for j in jobs]
    return {
        body["model"]: {k: r[k] for k in ("ok", "other", "ms", "ttft_ms")}
        for body, r in zip(models, results, strict=True)
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old", type=Path, required=True, help="checkout of the older version")
    parser.add_argument("--seconds", type=int, default=6)
    parser.add_argument("--reps", type=int, default=5)
    args = parser.parse_args()
    os.environ |= {
        "BENCH_DIR": str(HERE),
        "BENCH_PASSWORD": secrets.token_hex(16),
        "BENCH_SECRET": secrets.token_hex(32),
        "BENCH_FERNET": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        "BENCH_INTERNAL": secrets.token_hex(32),
        "BENCH_GATEWAY_PASSWORD": secrets.token_hex(16),
        "BENCH_WORKERS": "1",
    }
    run.engine = "rust"
    old, new = Version("old", args.old.resolve()), Version("new", HERE.parent)
    matched: dict = {n: {"old": [], "new": []} for n in MATCHED}
    only: dict = {n: [] for n in NEW}
    try:
        for v in (old, new):
            v.start()
        for v in (old, new):
            measure(v, "warm-up (discarded)", MATCHED["text x50"], 6)
        for rep in range(args.reps):
            print(f"--- repetition {rep + 1} of {args.reps}", flush=True)
            for name, case in MATCHED.items():
                # Who goes first alternates too.
                for v in (old, new) if rep % 2 == 0 else (new, old):
                    matched[name][v.tag].append(measure(v, name, case, args.seconds))
            for name, case in NEW.items():
                only[name].append(measure(new, name, case, args.seconds))
        together = concurrent_comparison(new, args.seconds)
    finally:
        for v in (old, new):
            v.stop()
    about = {
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "machine": run.machine(),
        "limits": {"cpus": 4, "memory_mib": 1024},
        "seconds_per_run": args.seconds,
        "repetitions": args.reps,
        "provider_ms": run.PROVIDER_MS,
        "note": "Simulated providers on the same machine. Medians, with the lowest and highest run",
    }
    OUT.mkdir(parents=True, exist_ok=True)
    report = {**about, "workloads": {}}
    for name, runs in matched.items():
        a, b = summary(runs["old"]), summary(runs["new"])
        ratio = {k: round(b[k]["median"] / a[k]["median"] - 1, 4) for k in a if a[k]["median"]}
        report["workloads"][name] = {"v0.2.0": a, "v0.3.0": b, "change": ratio}
    (OUT / "compare.json").write_text(json.dumps(report, indent=2) + "\n")
    found = {**about, "workloads": {n: summary(r) for n, r in only.items()},
             "four_models_at_once": together,
             "connection_check_ms_by_catalog_size": new.keys["new"]["check"],
             "discovery_ms_by_catalog_size": new.keys["new"]["discovery"]}  # fmt: skip
    (OUT / "new-in-0.3.json").write_text(json.dumps(found, indent=2) + "\n")
    for name, w in report["workloads"].items():
        c = w["change"]
        print(f"{name:32} rps {c['rps']:+.1%}  p50 {c['p50_ms']:+.1%}  p95 {c['p95_ms']:+.1%}"
              f"  cpu/request {c.get('cpu_ms_per_request', 0):+.1%}")  # fmt: skip


if __name__ == "__main__":
    main()
