"""Runs inside the API container after prepare.py's definitions. Works on v0.2.0 and later."""

import statistics
import time

FIXTURE = "http://ollama:11434"
PRICE = {"input_usd_per_mtok": "1", "output_usd_per_mtok": "2"}


async def ready(name: str, container: Container):  # type: ignore[no-untyped-def]
    http, path, providers = await team(container, name)
    key = await http.post(f"{path}/keys", json={"name": name})
    key.raise_for_status()
    limits = {"rpm": 1_000_000, "tpm": 1_000_000_000}
    (await http.put(f"{path}/rate-limits", json=limits)).raise_for_status()
    return http, path, providers, key.json()["key"]


async def policy(http, path, **changes) -> dict:  # type: ignore[no-untyped-def]
    policies = (await http.get(f"{path}/routing/policies")).json()
    found = next(p for p in policies if p["alias"] == "relay/auto")
    found.pop("updated_at")
    found |= changes
    policy_id = found.pop("id")
    (await http.put(f"{path}/routing/policies/{policy_id}", json=found)).raise_for_status()
    return found


async def ok(response) -> dict:  # type: ignore[no-untyped-def]
    if response.is_error:
        raise SystemExit(f"{response.request.method} {response.request.url} {response.text}")
    return response.json() if response.content else {}


async def native(http, path, providers) -> None:  # type: ignore[no-untyped-def]
    """Points the built-in deployments at the fixture. The same calls in both versions."""
    for slug in ("openai", "anthropic", "ollama"):
        base = f"{path}/providers/{providers[slug]['id']}"
        change = {"base_url": FIXTURE, "max_concurrency": 5000, "breaker_threshold": 1000}
        await ok(await http.patch(base, json=change))
        if slug != "ollama":
            await ok(await http.put(f"{base}/credential", json={"api_key": "bench-fixture-key"}))
        model = {"upstream_id": "bench", "display_name": "bench", "context_window": 100_000,
                 "max_output_tokens": 4096, "supports_tools": True, "price": PRICE}  # fmt: skip
        await ok(await http.post(f"{base}/models", json=model))
        await ok(await http.patch(base, json={"enabled": True}))


def spread(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    return {"median": round(statistics.median(ordered), 2), "min": round(ordered[0], 2),
            "max": round(ordered[-1], 2), "runs": len(ordered)}  # fmt: skip


async def timed(call, times: int) -> dict[str, float]:  # type: ignore[no-untyped-def]
    out = []
    for _ in range(times):
        start = time.perf_counter()
        await ok(await call())
        out.append((time.perf_counter() - start) * 1000)
    return spread(out)


async def new_only(container: Container) -> dict:
    """What v0.2.0 does not have: more presets, discovery, and many deployments at once."""
    http, path, _, key = await ready("ecosystem", container)
    out: dict = {"key": key, "team": path.rsplit("/", 1)[1], "discovery": {}, "check": {}}
    able = {"supports_tools": True, "supports_streaming_tools": True, "supports_json_schema": True}

    def model(name: str) -> dict:
        return {"upstream_id": name, "provider_model": "bench", "context_window": 100_000,
                "max_output_tokens": 4096, "price": PRICE, **able}  # fmt: skip

    async def add(slug: str, preset: str, base: str, models: list[dict]) -> str:
        body = {"preset": preset, "slug": slug, "name": slug, "base_url": base,
                "api_key": "bench-fixture-key", "models": models, "max_concurrency": 5000}  # fmt: skip
        made = (await ok(await http.post(f"{path}/providers", json=body)))["id"]
        await ok(await http.patch(f"{path}/providers/{made}", json={"breaker_threshold": 1000}))
        return made

    await add("compatible", "openai-compatible", f"{FIXTURE}/v1", [model("bench")])
    await add("gemini", "gemini", FIXTURE, [model("bench")])

    for size in (10, 100, 1000, 5000):
        base = f"{FIXTURE}/catalog/{size}/v1"
        body = {"preset": "openai-compatible", "base_url": base, "api_key": "bench-fixture-key"}
        call = lambda body=body: http.post(f"{path}/providers/validate", json=body)  # noqa: E731
        out["check"][size] = await timed(call, 3)
        made = await add(f"catalog-{size}", "openai-compatible", base, [])
        saved = []
        for _ in range(4):
            async with container.db.engine.begin() as db:  # skip the wait between two refreshes
                await db.exec_driver_sql("UPDATE providers SET discovery_attempted_at = NULL")
            once = await timed(lambda: http.post(f"{path}/providers/{made}/discover"), 1)  # noqa: B023
            saved.append(once["median"])
        out["discovery"][size] = spread(saved)

    # Policies over growing numbers of candidates, spread over several deployments.
    for d in range(9):
        await add(f"many-{d}", "openai-compatible", f"{FIXTURE}/v1", [model(f"m{i}") for i in range(6)])
    providers = (await http.get(f"{path}/providers")).json()
    ids = [m["id"] for p in providers if p["slug"].startswith("many-") for m in p["models"]]
    base = await policy(http, path)
    out["aliases"] = {}
    for count in (1, 10, 50):
        body = {**base, "alias": f"relay/of-{count}", "strategy": "balanced",
                "rules": [{"model_id": i} for i in ids[:count]]}  # fmt: skip
        await ok(await http.post(f"{path}/routing/policies", json=body))
        out["aliases"][count] = body["alias"]
    await http.aclose()
    return out


async def compare_setup() -> None:
    container = Container(get_settings())
    out: dict = {}
    http, path, providers, key = await ready("plain", container)
    await native(http, path, providers)
    out["plain"] = {"key": key, "team": path.rsplit("/", 1)[1]}
    await http.aclose()

    http, path, providers, key = await ready("fallback", container)
    models = {m["upstream_id"]: m["id"] for p in providers.values() for m in p["models"]}
    chain = [{"model_id": models[m]} for m in ("sim-gpt-small", "sim-claude-small")]
    await policy(http, path, rules=chain)
    # A 429 does not open the circuit, so the first choice is tried and left on every request.
    await container.registry.faults.set(
        UUID(providers["openai-sim"]["id"]), Fault("rate_limit", latency_ms=PROVIDER_MS)
    )
    out["fallback"] = {"key": key, "team": path.rsplit("/", 1)[1]}
    await http.aclose()
    if NEW:
        out["new"] = await new_only(container)
    print(json.dumps(out))


asyncio.run(compare_setup())
