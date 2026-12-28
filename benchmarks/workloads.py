#!/usr/bin/env python3
"""Load-tests tools, structured output, embeddings and fallback on the simulated providers.

Same isolated stack as run.py. Every workload runs at each concurrency level, the whole set is
repeated, and the medians and the spread are written to results/workloads-<engine>.json.

    python3 benchmarks/workloads.py --engine rust|python [--reps 3] [--levels 1,10,50,200]
"""

import argparse
import base64
import json
import os
import secrets
import statistics
import subprocess
from datetime import UTC, datetime

import run

SETUP = """
async def workloads() -> None:
    container = Container(get_settings())
    out = {}
    for name in ("plain", "fallback", "fallback_live"):
        http, path, providers = await team(container, name)
        r = await http.post(f"{path}/keys", json={"name": name})
        r.raise_for_status()
        limits = {"rpm": 1_000_000, "tpm": 1_000_000_000}
        (await http.put(f"{path}/rate-limits", json=limits)).raise_for_status()
        if name != "plain":
            # The first choice cannot call tools, the second fails, the third answers. A 503
            # opens its circuit, after which it is skipped; a 429 does not, so it is tried
            # on every request.
            mode = "http_503" if name == "fallback" else "rate_limit"
            models = {m["upstream_id"]: (p["id"], m["id"])
                      for p in providers.values() for m in p["models"]}
            provider, model = models["sim-gpt-large"]
            r2 = await http.patch(f"{path}/providers/{provider}/models/{model}",
                                  json={"supports_tools": False})
            r2.raise_for_status()
            policies = (await http.get(f"{path}/routing/policies")).json()
            policy = next(p for p in policies if p["alias"] == "relay/auto")
            policy_id = policy.pop("id")
            policy.pop("updated_at")
            chain = ("sim-gpt-large", "sim-gpt-small", "sim-claude-small")
            policy["rules"] = [{"model_id": models[m][1]} for m in chain]
            (await http.put(f"{path}/routing/policies/{policy_id}", json=policy)).raise_for_status()
            await container.registry.faults.set(
                UUID(providers["openai-sim"]["id"]), Fault(mode, latency_ms=PROVIDER_MS)
            )
        out[name] = {"key": r.json()["key"], "team": path.rsplit("/", 1)[1]}
        await http.aclose()
    print(json.dumps(out))


asyncio.run(workloads())
"""


def tool(name: str) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": f"Look up the {name} of a city",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }


def schema(fields: int) -> dict:
    kinds = ({"type": "string"}, {"type": "integer"}, {"type": "boolean"})
    if fields <= 4:
        properties = {f"field_{i}": kinds[i % 3] for i in range(fields)}
    else:  # nested objects with arrays, as a large extraction schema would be
        inner = schema(4)["json_schema"]["schema"]
        properties = {f"section_{i}": {"type": "array", "items": inner} for i in range(fields)}
    body = {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }
    return {"type": "json_schema", "json_schema": {"name": "report", "schema": body}}


def chat(content: str = "What does a gateway do?", **extra: object) -> dict:
    return {
        "model": "relay/auto",
        "messages": [{"role": "user", "content": content}],
        "max_tokens": 2000,
        "relay": {"cache": "bypass"},
        **extra,
    }


def embeddings(count: int) -> dict:
    texts = [f"Document {i}: a gateway routes requests to providers." for i in range(count)]
    return {"model": "openai-sim/sim-embed", "input": texts}


BATCH = 64
# name: (request body, team, inputs per request for embeddings)
WORKLOADS = {
    "text": (chat(), "plain", 0),
    "tool_single": (chat("weather in Delhi", tools=[tool("weather")]), "plain", 0),
    "tool_multiple": (
        chat("weather, time and news in Delhi",
             tools=[tool("weather"), tool("time"), tool("news")]),
        "plain", 0,
    ),
    "tool_stream": (chat("weather in Delhi", tools=[tool("weather")], stream=True), "plain", 0),
    "json_mode": (chat(response_format={"type": "json_object"}), "plain", 0),
    "schema_small": (chat(response_format=schema(4)), "plain", 0),
    "schema_large": (chat(response_format=schema(40)), "plain", 0),
    "embeddings_single": (embeddings(1), "plain", 1),
    "embeddings_batch": (embeddings(BATCH), "plain", BATCH),
    "capability_fallback": (
        chat("weather in Delhi", tools=[tool("weather")]), "fallback", 0,
    ),
    "capability_fallback_every_request": (
        chat("weather in Delhi", tools=[tool("weather")]), "fallback_live", 0,
    ),
}  # fmt: skip


def overhead(team: str, since: str) -> dict:
    """Time inside Relay excluding the provider, as each request record has it."""
    p50, p95, p99 = run.sql(
        "select coalesce(percentile_cont(0.5) within group (order by overhead_ms), 0), "
        "coalesce(percentile_cont(0.95) within group (order by overhead_ms), 0), "
        "coalesce(percentile_cont(0.99) within group (order by overhead_ms), 0) "
        f"from gateway_requests where team_id = '{team}' and created_at >= '{since}'"
    )
    return {"p50": float(p50), "p95": float(p95), "p99": float(p99)}


def measure(name: str, vus: int, seconds: int, keys: dict) -> dict:
    body, team, inputs = WORKLOADS[name]
    env = {"KEY": keys[team]["key"], "VUS": vus, "DURATION": f"{seconds}s",
           "BODY": json.dumps(body, separators=(",", ":"))}  # fmt: skip
    if inputs:
        env["ROUTE"] = "/v1/embeddings"
    if body.get("stream"):
        env["STREAM"] = 1
    since = run.sql("select now()")[0]
    out = run.load(f"{name} x{vus}", **env)
    total = sum(out[k] for k in ("ok", "limited", "budget", "other"))
    out["error_rate"] = round((total - out["ok"]) / max(total, 1), 5)
    if name.startswith("capability_fallback"):
        out["fell_back"] = (out["fallback_ms"] or {}).get("count", 0)
    if inputs:
        out["vectors_per_second"] = round(out["rps"] * inputs, 1)
    out["overhead_ms"] = overhead(keys[team]["team"], since)
    return out


def summary(runs: list[dict]) -> dict:
    def over(pick) -> dict:
        values = [pick(r) for r in runs]
        return {"median": round(statistics.median(values), 2),
                "min": round(min(values), 2), "max": round(max(values), 2)}  # fmt: skip

    out = {
        "rps": over(lambda r: r["rps"]),
        **{
            f"{k}_ms": over(lambda r, k=k: (r["ms"] or {}).get(k, 0)) for k in ("p50", "p95", "p99")
        },
        "overhead_p50_ms": over(lambda r: r["overhead_ms"]["p50"]),
        "overhead_p95_ms": over(lambda r: r["overhead_ms"]["p95"]),
        "cpu_cores": over(lambda r: r["cpu_cores"]),
        "cpu_ms_per_request": over(lambda r: r["cpu_ms_per_request"]),
        "memory_mib": over(lambda r: r["memory_mib"]),
        "memory_peak_mib": over(lambda r: r["memory_peak_mib"]),
        "error_rate": over(lambda r: r["error_rate"]),
    }
    if "vectors_per_second" in runs[0]:
        out["vectors_per_second"] = over(lambda r: r["vectors_per_second"])
    if runs[0].get("ttft_ms"):
        out["ttft_p50_ms"] = over(lambda r: r["ttft_ms"]["p50"])
        out["ttft_p95_ms"] = over(lambda r: r["ttft_ms"]["p95"])
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=run.SERVICES, default="rust")
    parser.add_argument("--seconds", type=int, default=8)
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--levels", default="1,10,50,200")
    parser.add_argument("--only", choices=WORKLOADS, help="one workload, in its own results file")
    args = parser.parse_args()
    chosen = [args.only] if args.only else list(WORKLOADS)
    run.engine = args.engine
    levels = [int(v) for v in args.levels.split(",")]
    os.environ |= {
        "BENCH_PASSWORD": secrets.token_hex(16),
        "BENCH_SECRET": secrets.token_hex(32),
        "BENCH_FERNET": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        "BENCH_INTERNAL": secrets.token_hex(32),
        "BENCH_GATEWAY_PASSWORD": secrets.token_hex(16),
        "BENCH_WORKERS": "4",
    }
    runs: dict = {name: {vus: [] for vus in levels} for name in chosen}
    try:
        up = ["up", "-d", "--build", "--wait", "postgres", "redis", "api", "gateway"]
        run.sh([*run.COMPOSE, *up])
        prepare = (run.HERE / "prepare.py").read_text().replace("asyncio.run(main())", SETUP)
        keys = json.loads(run.sh([*run.COMPOSE, "exec", "-T", "api", "python", "-"], prepare))
        measure("text", 50, 8, keys)  # warm-up, discarded
        for rep in range(args.reps):
            print(f"--- repetition {rep + 1} of {args.reps}", flush=True)
            for name in chosen:
                for vus in levels:
                    runs[name][vus].append(measure(name, vus, args.seconds, keys))
    finally:
        subprocess.run([*run.COMPOSE, "--profile", "load", "down", "-v"], capture_output=True)
    report = {
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "commit": run.sh(["git", "-C", str(run.HERE), "rev-parse", "--short", "HEAD"]).strip(),
        "machine": run.machine(),
        "engine": args.engine,
        "workers": 4 if args.engine == "python" else 1,
        "limits": {"cpus": 4, "memory_mib": 1024},
        "seconds_per_run": args.seconds,
        "repetitions": args.reps,
        "provider_ms": run.PROVIDER_MS,
        "embedding_batch": BATCH,
        "workloads": {
            name: {str(vus): {"summary": summary(r), "runs": r} for vus, r in by_level.items()}
            for name, by_level in runs.items()
        },
    }
    suffix = f"-{args.only}" if args.only else ""
    path = run.HERE / "results" / f"workloads-{args.engine}{suffix}.json"
    path.write_text(json.dumps(report, indent=2) + "\n")
    print("wrote", path)


if __name__ == "__main__":
    main()
