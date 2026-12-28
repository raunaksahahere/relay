#!/usr/bin/env python3
"""How long a routing decision takes as a policy grows, and in which stage of a request.

Same isolated stacks as compare.py: this checkout beside another one, under alternating load.
Stages are the distances between the entries of each request's own timeline.

    python3 benchmarks/routing.py --old <other checkout> [--reps 3] [--seconds 3]

Writes results/v0.3.0/routing.json. `make bench-routing` times the steps inside one decision.
"""

import argparse
import base64
import json
import os
import secrets
import statistics
from datetime import UTC, datetime
from pathlib import Path

import compare
import run

SIZES = (1, 5, 10, 25, 50, 100)
SETUP = """
async def routing_setup() -> None:
    container = Container(get_settings())
    http, path, _, key = await ready("routing", container)
    price = {"input_usd_per_mtok": "1", "output_usd_per_mtok": "2"}
    ids = []
    for d in range(17):
        models = [{"upstream_id": f"m{i}", "provider_model": "bench", "context_window": 100_000,
                   "max_output_tokens": 4096, "price": price} for i in range(6)]
        body = {"preset": "openai-compatible", "slug": f"many-{d}", "name": f"many-{d}",
                "base_url": f"{FIXTURE}/v1", "api_key": "bench-fixture-key", "models": models,
                "max_concurrency": 5000}
        made = await ok(await http.post(f"{path}/providers", json=body))
        await ok(await http.patch(f"{path}/providers/{made['id']}", json={"breaker_threshold": 1000}))
    for p in (await http.get(f"{path}/providers")).json():
        ids += [m["id"] for m in p["models"] if p["slug"].startswith("many-")]
    base = await policy(http, path)
    for size in SIZES:
        # The API stops at 50 models, so the rest of the largest policy is written directly.
        body = {**base, "alias": f"relay/of-{size}", "strategy": "balanced",
                "rules": [{"model_id": i} for i in ids[: min(size, 50)]]}
        await ok(await http.post(f"{path}/routing/policies", json=body))
        async with container.db.engine.begin() as db:
            for position in range(50, size):
                await db.exec_driver_sql(
                    "INSERT INTO routing_rules (id, policy_id, model_id, position, weight) "
                    "SELECT gen_random_uuid(), id, $1::text::uuid, $2::int, 1 "
                    "FROM routing_policies WHERE alias = $3::text",
                    (ids[position], position, f"relay/of-{size}"))
    # A last change through the API makes the gateway load all of it.
    limits = {"rpm": 1_000_001, "tpm": 1_000_000_000}
    (await http.put(f"{path}/rate-limits", json=limits)).raise_for_status()
    await http.aclose()
    print(json.dumps({"new": {"key": key, "team": path.rsplit("/", 1)[1]}}))


asyncio.run(routing_setup())
"""
STAGES = """
with steps as (
  select r.id, r.latency_ms, e.i, e.v->>'stage' as stage, (e.v->>'t')::float as t,
    lag((e.v->>'t')::float) over (partition by r.id order by e.i) as before
  from gateway_requests r, jsonb_array_elements(r.timeline) with ordinality e(v, i)
  where r.team_id = '{team}' and r.created_at >= '{since}' and r.status = 'success'),
stages as (
  select stage, percentile_cont(0.5) within group (order by t - coalesce(before, 0)) as ms,
    min(i) as i from steps group by stage)
select string_agg(stage || '=' || round(ms::numeric, 3), ',' order by i) from stages
"""


def measure(version: compare.Version, size: int, clients: int, seconds: int) -> dict:
    since = datetime.now(UTC).isoformat()
    body = compare.chat(f"relay/of-{size}")
    out = compare.measure(version, f"{size} models x{clients}", (body, "new", clients), seconds)
    found = run.sql(STAGES.format(team=version.keys["new"]["team"], since=since))[0]
    out["stages"] = {k: float(v) for k, v in (s.split("=") for s in found.split(","))}
    out["candidates"], out["decision_bytes"] = map(int, run.sql(
        "select jsonb_array_length(routing->'candidates'), length(routing::text) "
        f"from gateway_requests where created_at >= '{since}' and status = 'success' limit 1"
    ))  # fmt: skip
    assert out["candidates"] == size, out["candidates"]
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old", type=Path, required=True)
    parser.add_argument("--seconds", type=int, default=3)
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--clients", default="1,50")
    args = parser.parse_args()
    os.environ |= {
        "BENCH_DIR": str(run.HERE), "BENCH_WORKERS": "1",
        "BENCH_PASSWORD": secrets.token_hex(16), "BENCH_SECRET": secrets.token_hex(32),
        "BENCH_FERNET": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(),
        "BENCH_INTERNAL": secrets.token_hex(32), "BENCH_GATEWAY_PASSWORD": secrets.token_hex(16),
    }  # fmt: skip
    run.engine = "rust"
    versions = (compare.Version("old", args.old.resolve()), compare.Version("new", run.HERE.parent))
    setup = (run.HERE / "compare_setup.py").read_text()
    setup = setup.replace("asyncio.run(compare_setup())", f"SIZES = {SIZES}\n{SETUP}")
    runs: dict = {}
    try:
        for v in versions:
            v.start(setup)
            measure(v, 10, 50, 5)  # warm-up, discarded
        for rep in range(args.reps):
            for clients in map(int, args.clients.split(",")):
                for size in SIZES:
                    for v in versions if rep % 2 == 0 else versions[::-1]:
                        found = measure(v, size, clients, args.seconds)
                        runs.setdefault((clients, size, v.tag), []).append(found)
    finally:
        for v in versions:
            v.stop()
    cases = []
    for (clients, size, tag), found in runs.items():
        cases.append({
            "clients": clients, "models": size, "version": tag, **compare.summary(found),
            "decision_bytes": found[0]["decision_bytes"],
            "stages_ms": {k: round(statistics.median(r["stages"].get(k, 0) for r in found), 3)
                          for k in found[0]["stages"]},
        })  # fmt: skip
    out = {"measured_at": datetime.now(UTC).isoformat(timespec="seconds"), "machine": run.machine(),
           "seconds_per_run": args.seconds, "repetitions": args.reps, "provider_ms": run.PROVIDER_MS,
           "cases": cases}  # fmt: skip
    compare.OUT.mkdir(parents=True, exist_ok=True)
    (compare.OUT / "routing.json").write_text(json.dumps(out, indent=2) + "\n")


if __name__ == "__main__":
    main()
