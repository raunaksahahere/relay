#!/usr/bin/env python3
"""Compares the Rust gateway of this checkout with an earlier version, side by side.

Both versions run at once as separate Compose projects with the same limits, secrets and local
fixture providers. The load alternates between them, so a slow moment of the machine hits both,
and only one is loaded at a time. Never contacts a real provider.

    mkdir /tmp/relay-old && git archive <older commit> | tar -x -C /tmp/relay-old
    python3 benchmarks/compare.py --old /tmp/relay-old [--reps 5] [--seconds 6]

Writes compare.json and new.json to results/<version of this checkout>. The files of earlier versions
were made by this script as it was then.
"""

import argparse
import base64
import json
import os
import re
import secrets
import statistics
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import run
import workloads

HERE = run.HERE


def chat(model: str, **extra: object) -> dict:
    return workloads.chat(**extra) | {"model": model, "max_tokens": 200}


def respond(model: str, **extra: object) -> dict:
    return {"model": model, "max_output_tokens": 200, "store": False,
            "input": "What does a gateway do?", **extra}  # fmt: skip


TOOL = [workloads.tool("weather")]
SIM = "openai-sim/sim-gpt-small"
# name: (request, team, clients). The same in both versions.
MATCHED = {
    "text x1": (chat(SIM), "plain", 1),
    "text x10": (chat(SIM), "plain", 10),
    "text x25": (chat(SIM), "plain", 25),
    "text x50": (chat(SIM), "plain", 50),
    "text x100": (chat(SIM), "plain", 100),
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
    "OpenAI-compatible x50": (chat("compatible/bench"), "many", 50),
    "Gemini, stream x50": (chat("gemini/bench", stream=True), "many", 50),
    "policy of 50 models x50": (chat("relay/of-50"), "many", 50),
}  # fmt: skip
PROMPT = {"model": SIM, "max_tokens": 200, "messages": [],
          "relay": {"cache": "bypass", "prompt": {"name": "bench", "variables": {"question": "What?"}}}}  # fmt: skip


def message(model: str, **extra: object) -> dict:
    text = {"role": "user", "content": "What does a gateway do?"}
    return {"model": model, "max_tokens": 200, "messages": [text], **extra}


# Only this version has them. The first is the measure for those after it: the same request, on a
# team without any of the controls. "translated" goes to a provider with another format.
NEW = {
    "nothing on x50": (chat(SIM), "plain", 50),
    "session, project and end user x50": (chat(SIM), "labels", 50),
    "budget of a project and per end user x50": (chat(SIM), "ceilings", 50),
    "a budget of the team x50": (chat(SIM), "budgeted", 50),
    "prompt by name x50": (PROMPT, "prompts", 50),
    "conditions on every rule x50": (chat("relay/auto"), "conditions", 50),
    "the same policy without conditions x50": (chat("relay/auto"), "plain", 50),
    "guardrails, preview x50": (chat(SIM), "watched", 50),
    "guardrails, enforced x50": (chat(SIM), "guarded", 50),
    "nothing on, stream x50": (chat(SIM, stream=True), "plain", 50),
    "guardrails, enforced, stream held x50": (chat(SIM, stream=True), "guarded", 50),
    "Messages, native x50": (message("anthropic/bench"), "plain", 50),
    "Messages, native stream x50": (message("anthropic/bench", stream=True), "plain", 50),
    "Messages, translated x50": (message("openai/bench"), "plain", 50),
    "similar question, observed x50": (chat("relay/fast"), "semantic", 50),
    "similar question, answered from the cache x50": (chat("relay/auto"), "semantic", 50),
}  # fmt: skip
for name in list(NEW)[-2:]:
    # A bypass would include this cache too. The embedding takes as long as the provider: 50 ms.
    asks = {"temperature": 0, "relay": {"semantic_cache": True}}
    NEW[name] = (NEW[name][0] | asks, *NEW[name][1:])
LABELS = {"X-Relay-Project": "bench", "X-Relay-End-User": "someone", "X-Relay-Session-Id": "bench-1"}
# Runs next to the gateway. Unlike k6 it reads the events, so it knows when text arrived.
FIRST = """
import json, statistics, time, httpx
found = {}
with httpx.Client(timeout=30, headers={"Authorization": "Bearer KEY", "Anthropic-Version": "2023-06-01"}) as http:
    for name, path, body in CASES:
        first, text = [], []
        for _ in range(60):
            start = time.perf_counter()
            with http.stream("POST", "http://gateway:8080" + path, json=body) as r:
                seen = False
                for line in r.iter_lines():
                    if line.startswith("data: {") and not seen:
                        first.append(time.perf_counter() - start)
                        seen = True
                    if any(t in line for t in ('"content":"', "output_text.delta", "text_delta")):
                        text.append(time.perf_counter() - start)
                        break
        ms = lambda v: {"p50": round(statistics.median(v) * 1000, 2),
                        "p95": round(sorted(v)[int(len(v) * 0.95)] * 1000, 2), "count": len(v)}
        found[name] = {"first_event_ms": ms(first), "first_text_ms": ms(text)}
print(json.dumps(found))
"""


class Version:
    def __init__(self, tag: str, root: Path) -> None:
        self.tag, self.root = tag, root
        self.project = f"relay-bench-{tag}"
        self.compose = ["docker", "compose", "-p", self.project,
                        "-f", str(root / "benchmarks" / "docker-compose.yml"),
                        "-f", str(HERE / "compare.yml")]  # fmt: skip
        self.keys: dict = {}
        self.setup: str | bool = tag == "new"

    def use(self) -> None:
        run.PROJECT, run.COMPOSE = self.project, self.compose
        os.environ["BENCH_TAG"] = self.tag

    def start(self) -> None:
        self.use()
        run.sh([*self.compose, "build", "migrate", "api", "gateway"])
        services = ["postgres", "redis", "api", "gateway", "ollama"]
        run.sh([*self.compose, "up", "-d", "--wait", *services])
        run.sql("create extension if not exists pg_stat_statements")
        prepare = (self.root / "benchmarks" / "prepare.py").read_text()
        setup = (HERE / "compare_setup.py").read_text()
        code = prepare.replace("asyncio.run(main())", f"NEW = {self.setup!r}\n{setup}")
        self.keys = json.loads(
            run.sh([*self.compose, "exec", "-T", "api", "python", "-"], code).splitlines()[-1]
        )

    def stop(self) -> None:
        self.use()
        subprocess.run([*self.compose, "--profile", "load", "down", "-v"], capture_output=True)


def measure(version: Version, name: str, case: tuple[dict, str, int], seconds: int,
            expect: str | None = None) -> dict:  # fmt: skip
    body, team, clients = case
    version.use()
    env: dict = {"KEY": version.keys[team]["key"], "VUS": clients, "DURATION": f"{seconds}s",
                 "BODY": json.dumps(body, separators=(",", ":"))}  # fmt: skip
    if "input" in body:
        env["ROUTE"] = "/v1/embeddings"
    if name.startswith("Messages"):
        env["ROUTE"] = "/v1/messages"
        env["HEADERS"] = json.dumps({"Anthropic-Version": "2023-06-01"})
    if team in ("labels", "ceilings"):
        env["HEADERS"] = json.dumps(LABELS)
    if body.get("stream"):
        env["STREAM"] = 1
    if "VARIES" in env["BODY"]:
        env["VARY"] = "VARIES"
    if expect:
        env["EXPECT"] = expect
    since = run.sql("select now()")[0]
    run.sql("select pg_stat_statements_reset()")
    out = run.load(f"{version.tag:4}{name}", **env)
    total = sum(out[k] for k in ("ok", "limited", "budget", "other"))
    if total != out["ok"] or not total:  # a refused request is fast, and proves nothing
        raise SystemExit(f"{version.tag} {name}: {total - out['ok']} of {total} requests failed")
    out["error_rate"] = 0.0
    # The first questions of a run find nothing yet, all other answers have to be as expected.
    if expect and out["unexpected"] > max(2 * clients, total // 50):
        raise SystemExit(f"{name}: {out['unexpected']} of {total} were not '{expect}'")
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


def first_text(version: Version) -> dict:
    """Time to the first event and to the first text, one request at a time."""
    version.use()
    cases = [
        ("chat", "/v1/chat/completions", chat(SIM, stream=True)),
        ("Responses", "/v1/responses", respond(SIM, stream=True)),
    ]
    if version.tag == "new":
        translated = message(SIM, stream=True)
        cases.append(("Messages, translated", "/v1/messages", translated))
    code = FIRST.replace("KEY", version.keys["plain"]["key"]).replace("CASES", repr(cases))
    return json.loads(run.sh([*version.compose, "exec", "-T", "api", "python", "-"], code))


def version_of(root: Path) -> str:
    found = re.search(r'(?m)^version = "(.+)"', (root / "apps/gateway/Cargo.toml").read_text())
    assert found
    return f"v{found[1]}"


def redo(new: Version, name: str, seconds: int, reps: int) -> None:
    file = HERE / "results" / version_of(new.root) / "new.json"
    found = json.loads(file.read_text())
    try:
        new.start()
        measure(new, "warm-up (discarded)", MATCHED["text x50"], 6)
        runs = [measure(new, name, NEW[name], seconds) for _ in range(reps)]
    finally:
        new.stop()
    now = datetime.now(UTC).isoformat(timespec="seconds")
    found["workloads"][name] = {**summary(runs), "measured_at": now}
    file.write_text(json.dumps(found, indent=2) + "\n")


def recheck(old: Version, new: Version, names: list, seconds: int, reps: int) -> None:
    """More runs of a few workloads. Every single run is kept, and none is left out."""
    runs: dict = {n: {"old": [], "new": []} for n in names}
    try:
        for v in (old, new):
            v.start()
        for v in (old, new):
            measure(v, "warm-up (discarded)", MATCHED["text x50"], 6)
        for rep in range(reps):
            for name in names:
                for v in (old, new) if rep % 2 == 0 else (new, old):
                    runs[name][v.tag].append(measure(v, name, MATCHED[name], seconds))
    finally:
        for v in (old, new):
            v.stop()
    label = {"old": version_of(old.root), "new": version_of(new.root)}
    out = {"measured_at": datetime.now(UTC).isoformat(timespec="seconds"), "machine": run.machine(),
           "seconds_per_run": seconds, "repetitions": reps, "workloads": {}}  # fmt: skip
    for name, found in runs.items():
        out["workloads"][name] = {
            label[tag]: {**summary(r), "every_rps": [x["rps"] for x in r]} for tag, r in found.items()
        }
        a, b = (statistics.median(x["rps"] for x in found[t]) for t in ("old", "new"))
        print(f"{name:32} rps {b / a - 1:+.1%}")
    file = HERE / "results" / version_of(new.root) / "recheck.json"
    file.write_text(json.dumps(out, indent=2) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old", type=Path, required=True, help="checkout of the older version")
    parser.add_argument("--seconds", type=int, default=6)
    parser.add_argument("--reps", type=int, default=5)
    parser.add_argument("--redo", choices=NEW, help="repeat one new workload and update new.json")
    parser.add_argument("--only", nargs="+", choices=MATCHED, metavar="NAME",
                        help="repeat these matched workloads and write recheck.json")  # fmt: skip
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
    if args.only:
        return recheck(old, new, args.only, args.seconds, args.reps)
    if args.redo:
        return redo(new, args.redo, args.seconds, args.reps)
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
        first = {version_of(v.root): first_text(v) for v in (old, new)}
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
    names = version_of(old.root), version_of(new.root)
    out = HERE / "results" / names[1]
    out.mkdir(parents=True, exist_ok=True)
    report = {**about, "workloads": {}}
    for name, runs in matched.items():
        a, b = summary(runs["old"]), summary(runs["new"])
        ratio = {k: round(b[k]["median"] / a[k]["median"] - 1, 4) for k in a if a[k]["median"]}
        report["workloads"][name] = {names[0]: a, names[1]: b, "change": ratio}
    (out / "compare.json").write_text(json.dumps(report, indent=2) + "\n")
    found = {**about, "workloads": {n: summary(r) for n, r in only.items()},
             "first_event_and_text": first}  # fmt: skip
    (out / "new.json").write_text(json.dumps(found, indent=2) + "\n")
    for name, w in report["workloads"].items():
        c = w["change"]
        print(f"{name:32} rps {c['rps']:+.1%}  p50 {c['p50_ms']:+.1%}  p95 {c['p95_ms']:+.1%}"
              f"  cpu/request {c.get('cpu_ms_per_request', 0):+.1%}")  # fmt: skip


if __name__ == "__main__":
    main()
