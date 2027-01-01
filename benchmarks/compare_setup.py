"""Runs inside the API container after prepare.py's definitions. Works on v0.4.0 and later."""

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
        if slug != "ollama":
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


async def controls(container: Container, out: dict) -> None:
    """One team for each control of 0.5.0 and 0.6.0."""
    clients: dict = {}

    async def add(name: str):  # type: ignore[no-untyped-def]
        http, path, _, key = await ready(name, container)
        out[name] = {"key": key, "team": path.rsplit("/", 1)[1]}
        clients[name] = (http, path)
        return http, path

    await add("labels")
    http, path = await add("budgeted")
    limit = {"period": "monthly", "limit_usd": "1000"}
    await ok(await http.post(f"{path}/budgets", json={**limit, "name": "team"}))

    http, path = await add("ceilings")
    for scope in ({"project": "bench"}, {"per_end_user": True}):
        await ok(await http.post(f"{path}/budgets", json={**limit, "name": str(scope), **scope}))
    made = await ok(await http.post(f"{path}/keys", json={"name": "bench", "project": "bench"}))
    out["ceilings"]["key"] = made["key"]

    http, path = await add("prompts")
    lines = [{"role": "system", "content": "Answer briefly."}, {"role": "user", "content": "{{question}}"}]
    draft = {"messages": lines, "variables": {"question": {"type": "string"}}}
    prompt = await ok(await http.post(f"{path}/prompts", json={"name": "bench", "draft": draft}))
    base = f"{path}/prompts/{prompt['id']}"
    revision = (await ok(await http.get(base)))["draft_revision"]
    await ok(await http.post(f"{base}/versions", json={"revision": revision}))
    await ok(await http.put(f"{base}/labels/production", json={"version": 1}))

    http, path = await add("conditions")
    when = {"max_input_tokens": 50_000, "tools": False, "images": False}
    now = await policy(http, path)
    rules = [{"model_id": r["model_id"], "conditions": when} for r in now["rules"]]
    await policy(http, path, rules=rules)

    every = {"patterns": ["email", "card", "secret", "phone", "iban", "us_ssn", "ip_address"]}
    for name, mode in (("watched", "preview"), ("guarded", "enforce")):
        http, path = await add(name)
        rule = {"name": "data", "kind": "patterns", "stage": "both", "action": "redact", "mode": mode}
        await ok(await http.post(f"{path}/guardrails", json={**rule, "settings": every}))
        words = {"name": "words", "kind": "words", "stage": "both", "action": "block", "mode": mode}
        body = {**words, "settings": {"words": [f"project {n}" for n in range(50)]}}
        await ok(await http.post(f"{path}/guardrails", json=body))


    # A server signs up only so many teams an hour. This one has no other use of these aliases.
    http, path = clients["prompts"]
    out["semantic"] = out["prompts"]
    providers = await ok(await http.get(f"{path}/providers"))
    words = next(m["id"] for p in providers for m in p["models"]
                 if m["upstream_id"] == "sim-embed-words")  # fmt: skip
    for alias, mode in (("relay/fast", "observe"), ("relay/auto", "serve")):
        body = {"alias": alias, "embedding_model_id": words, "mode": mode,
                "confirm": True, "ttl_seconds": 86_400}  # fmt: skip
        await ok(await http.post(f"{path}/semantic-caches", json=body))


async def insights(container: Container, out: dict) -> None:
    """The caches of 0.6.0, one team for each, and a key that may simulate for the first team."""
    http, path = out.pop("plain_http")
    made = {"name": "simulate", "scopes": ["read", "simulate"]}
    key = (await ok(await http.post(f"{path}/keys", json=made)))["key"]
    out["simulate"] = {"key": key}
    for name in ("exact", "semantic"):
        http, path, providers, key = await ready(name, container)
        out[name] = {"key": key, "team": path.rsplit("/", 1)[1]}
        if name == "exact":
            on = {"cache_enabled": True, "cache_ttl_seconds": 86_400}
            await ok(await http.patch(f"{path}/cache", json=on))
            continue
        words = next(m["id"] for m in providers["openai-sim"]["models"]
                     if m["upstream_id"] == "sim-embed-words")  # fmt: skip
        for alias, mode in (("relay/fast", "observe"), ("relay/auto", "serve")):
            body = {"alias": alias, "embedding_model_id": words, "mode": mode, "confirm": True,
                    "ttl_seconds": 86_400, "max_entries": 10_000}  # fmt: skip
            await ok(await http.post(f"{path}/semantic-caches", json=body))
        # Answers from another deployment than embeddings, so that each has its own delay.
        every = await ok(await http.get(f"{path}/routing/policies"))
        fast = next(p for p in every if p["alias"] == "relay/fast")
        claude = next(m["id"] for m in providers["anthropic-sim"]["models"]
                      if m["upstream_id"] == "sim-claude-small")  # fmt: skip
        own = {k: v for k, v in fast.items() if k not in ("id", "updated_at")}
        own |= {"alias": "relay/paid", "strategy": "priority", "max_retries": 0,
                "attempt_timeout_ms": 10_000, "rules": [{"model_id": claude}]}  # fmt: skip
        await ok(await http.post(f"{path}/routing/policies", json=own))
        body = {"alias": "relay/paid", "embedding_model_id": words, "mode": "serve",
                "confirm": True, "ttl_seconds": 86_400, "max_entries": 10_000}  # fmt: skip
        await ok(await http.post(f"{path}/semantic-caches", json=body))
        out[name]["slow"] = {k: providers[f"{k}-sim"]["id"] for k in ("openai", "anthropic")}


async def compare_setup() -> None:
    container = Container(get_settings())
    out: dict = {}
    http, path, providers, key = await ready("plain", container)
    await native(http, path, providers)
    out["plain"] = {"key": key, "team": path.rsplit("/", 1)[1]}
    if NEW == "insights":
        out["plain_http"] = (http, path)
    else:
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
    if NEW == "insights":
        await insights(container, out)
    elif NEW:
        await controls(container, out)
    print(json.dumps(out))


asyncio.run(compare_setup())
