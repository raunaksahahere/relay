"""Runs inside the API container after prepare.py's definitions. Works on v0.3.0 and later."""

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
        made = await ok(await http.post(f"{base}/models", json=model))
        if NEW and slug != "ollama":  # 0.3.0 has no such fields
            image = {"supports_vision": True, "image_rule": {"method": "fixed", "tokens": 1000}}
            native = {"supports_responses": True, "supports_responses_tools": True,
                      "supports_json_schema": True}  # fmt: skip
            change = image | (native if slug == "openai" else {})
            await ok(await http.patch(f"{base}/models/{made['id']}", json=change))
        await ok(await http.patch(base, json={"enabled": True}))


async def many(container: Container) -> dict:
    """More presets, and policies over many deployments."""
    http, path, _, key = await ready("ecosystem", container)
    out: dict = {"key": key, "team": path.rsplit("/", 1)[1]}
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
    out["many"] = await many(container)
    print(json.dumps(out))


asyncio.run(compare_setup())
