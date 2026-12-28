#!/usr/bin/env python3
"""Compares the Rust gateway of this checkout with an earlier version, side by side.

Both versions run at once as separate Compose projects with the same limits, secrets and local
fixture providers. The load alternates between them, so a slow moment of the machine hits both,
and only one is loaded at a time. Never contacts a real provider.

    git worktree add /tmp/relay-old v0.3.0     # or any checkout of the older version
    python3 benchmarks/compare.py --old /tmp/relay-old [--reps 5] [--seconds 6]

Writes compare.json and new.json to results/<version of this checkout>. The files in results/v0.3.0
were made by this script as it was in v0.3.0.
"""

import argparse
import base64
import json
import os
import random
import re
import secrets
import statistics
import struct
import subprocess
import zlib
from datetime import UTC, datetime
from pathlib import Path

import run
import workloads

HERE = run.HERE


def chat(model: str, **extra: object) -> dict:
    return workloads.chat(**extra) | {"model": model, "max_tokens": 200}


def image(seed: int) -> str:
    """A PNG of 512 by 384 random grey pixels: about 200 KB, and always the same."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    pixels = random.Random(seed)
    rows = b"".join(b"\0" + pixels.randbytes(512) for _ in range(384))
    head = struct.pack(">IIBBBBB", 512, 384, 8, 0, 0, 0, 0)
    chunks = chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(rows, 0)) + chunk(b"IEND", b"")
    raw = b"\x89PNG\r\n\x1a\n" + chunks
    return f"data:image/png;base64,{base64.b64encode(raw).decode()}"


def respond(model: str, images: int = 0, **extra: object) -> dict:
    text = {"type": "input_text", "text": "What does a gateway do?"}
    parts = [{"type": "input_image", "image_url": image(i)} for i in range(images)]
    return {"model": model, "max_output_tokens": 200, "store": False,
            "input": [{"role": "user", "content": [text, *parts]}], **extra}  # fmt: skip


def seeing(model: str, images: int) -> dict:
    parts = [{"type": "image_url", "image_url": {"url": image(i)}} for i in range(images)]
    text = {"type": "text", "text": "What does a gateway do?"}
    return chat(model) | {"messages": [{"role": "user", "content": [text, *parts]}]}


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
    "OpenAI-compatible x50": (chat("compatible/bench"), "many", 50),
    "Gemini, stream x50": (chat("gemini/bench", stream=True), "many", 50),
    "policy of 50 models x50": (chat("relay/of-50"), "many", 50),
}  # fmt: skip
FLAT = [{"type": "function", **TOOL[0]["function"]}]
FORMAT = {"format": {"type": "json_schema", **workloads.schema(4)["json_schema"]}}
# Only this version has them. "translated" goes to a provider without a Responses API.
NEW = {
    "Responses x50": (respond("openai/bench"), "plain", 50),
    "Responses, stream x50": (respond("openai/bench", stream=True), "plain", 50),
    "Responses, translated x50": (respond("anthropic/bench"), "plain", 50),
    "Responses, translated stream x50": (respond("anthropic/bench", stream=True), "plain", 50),
    "Responses, tools x50": (respond("openai/bench", tools=FLAT), "plain", 50),
    "Responses, JSON schema x50": (respond("openai/bench", text=FORMAT), "plain", 50),
    "Responses, 1 image x10": (respond("openai/bench", 1), "plain", 10),
    "Responses, 4 images x10": (respond("openai/bench", 4), "plain", 10),
    "chat, 1 image x10": (seeing("openai/bench", 1), "plain", 10),
    "chat, 1 image to Anthropic x10": (seeing("anthropic/bench", 1), "plain", 10),
}  # fmt: skip
# Runs next to the gateway. Unlike k6 it reads the events, so it knows when text arrived.
FIRST = """
import json, statistics, time, httpx
found = {}
with httpx.Client(timeout=30, headers={"Authorization": "Bearer KEY"}) as http:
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
                    if '"content":"' in line or "output_text.delta" in line:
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
        code = prepare.replace("asyncio.run(main())", f"NEW = {self.tag == 'new'}\n{setup}")
        self.keys = json.loads(
            run.sh([*self.compose, "exec", "-T", "api", "python", "-"], code).splitlines()[-1]
        )

    def stop(self) -> None:
        self.use()
        subprocess.run([*self.compose, "--profile", "load", "down", "-v"], capture_output=True)


def is_embedding(body: dict) -> bool:
    return "max_output_tokens" not in body


def measure(version: Version, name: str, case: tuple[dict, str, int], seconds: int) -> dict:
    body, team, clients = case
    version.use()
    env: dict = {"KEY": version.keys[team]["key"], "VUS": clients, "DURATION": f"{seconds}s",
                 "BODY": json.dumps(body, separators=(",", ":"))}  # fmt: skip
    if "input" in body:
        env["ROUTE"] = "/v1/embeddings" if is_embedding(body) else "/v1/responses"
    if body.get("stream"):
        env["STREAM"] = 1
    since = run.sql("select now()")[0]
    run.sql("select pg_stat_statements_reset()")
    out = run.load(f"{version.tag:4}{name}", **env)
    total = sum(out[k] for k in ("ok", "limited", "budget", "other"))
    if total != out["ok"] or not total:  # a refused request is fast, and proves nothing
        raise SystemExit(f"{version.tag} {name}: {total - out['ok']} of {total} requests failed")
    out["error_rate"] = 0.0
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
    cases = [("chat", "/v1/chat/completions", chat(SIM, stream=True))]
    if version.tag == "new":
        for name, model in (("Responses", SIM), ("Responses, translated", "anthropic-sim/sim-claude-small")):
            cases.append((name, "/v1/responses", respond(model, stream=True)))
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old", type=Path, required=True, help="checkout of the older version")
    parser.add_argument("--seconds", type=int, default=6)
    parser.add_argument("--reps", type=int, default=5)
    parser.add_argument("--redo", choices=NEW, help="repeat one new workload and update new.json")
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
