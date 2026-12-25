"""Runs inside the API container: creates one team per experiment and prints their keys.

Simulated providers answer after exactly 50 ms, so anything above that is Relay, the network
and queueing.
"""

import asyncio
import json
from uuid import UUID, uuid4

import httpx

from app.core.config import get_settings
from app.core.container import Container
from app.providers.mock import Fault

PROVIDER_MS = 50
# High enough that neither the concurrency cap nor the breaker hides what is measured.
TUNED = {"max_concurrency": 5000, "breaker_threshold": 1000}


async def team(container: Container, name: str) -> tuple[httpx.AsyncClient, str, dict[str, dict]]:
    settings = get_settings()
    http = httpx.AsyncClient(
        base_url="http://127.0.0.1:8000/api", timeout=30, headers={"Origin": settings.web_origin}
    )
    account = {
        "email": f"{name}-{uuid4().hex[:8]}@example.com",
        "name": "Benchmark",
        "password": uuid4().hex,
        "team_name": name,
    }
    (await http.post("/auth/register", json=account)).raise_for_status()
    me = (await http.get("/auth/me")).json()
    http.headers["X-CSRF-Token"] = me["csrf_token"]
    path = f"/teams/{me['teams'][0]['id']}"
    providers = {p["slug"]: p for p in (await http.get(f"{path}/providers")).json()}
    for p in providers.values():
        if p["slug"].endswith("-sim"):
            r = await http.patch(f"{path}/providers/{p['id']}", json=TUNED)
            r.raise_for_status()
            await container.registry.faults.set(UUID(p["id"]), Fault(None, latency_ms=PROVIDER_MS))
    # A fixed order, so every request takes the same path.
    ids = {m["upstream_id"]: m["id"] for p in providers.values() for m in p["models"]}
    policies = (await http.get(f"{path}/routing/policies")).json()
    policy = next(p for p in policies if p["alias"] == "relay/auto")
    policy_id = policy.pop("id")
    policy.pop("updated_at")
    policy |= {
        "strategy": "priority",
        "rules": [{"model_id": ids[m]} for m in ("sim-gpt-small", "sim-claude-small")],
        "max_retries": 0,
    }
    (await http.put(f"{path}/routing/policies/{policy_id}", json=policy)).raise_for_status()
    return http, path, providers


async def main() -> None:
    container = Container(get_settings())
    out: dict[str, dict[str, str]] = {}
    for name in ("plain", "budgeted", "fallback", "limited", "overspend"):
        http, path, providers = await team(container, name)
        (await http.patch(f"{path}/cache", json={"cache_enabled": True})).raise_for_status()
        r = await http.post(f"{path}/keys", json={"name": name})
        r.raise_for_status()
        if name in ("budgeted", "overspend"):
            limit = "1000" if name == "budgeted" else "0.01"
            budget = {"name": name, "period": "monthly", "limit_usd": limit}
            (await http.post(f"{path}/budgets", json=budget)).raise_for_status()
        # New teams start with a default limit, which would otherwise cap every run. Raising it
        # keeps the limiter in the measured path.
        limits = {"rpm": 1_000_000, "tpm": 1_000_000_000}
        if name == "limited":
            limits = {"rpm": 600, "rpm_burst": 50}
        (await http.put(f"{path}/rate-limits", json=limits)).raise_for_status()
        if name == "fallback":
            fault = Fault("http_503")
            await container.registry.faults.set(UUID(providers["openai-sim"]["id"]), fault)
        out[name] = {"key": r.json()["key"], "team": path.rsplit("/", 1)[1]}
        await http.aclose()
    print(json.dumps(out))


asyncio.run(main())
