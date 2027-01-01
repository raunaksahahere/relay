"""Setting up, discovering, importing, pricing and diagnosing provider deployments."""

import asyncio
import json
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from http.server import ThreadingHTTPServer
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import update

from app.core.container import Container
from app.models import Provider
from app.workers.main import check_health, refresh_models
from tests import model_server
from tests.conftest import ENGINE, Tenant, sign_up

pytestmark = pytest.mark.integration
rust_only = pytest.mark.skipif(ENGINE != "rust", reason="newer providers need the Rust gateway")

KEY = "disposable-model-server-key"


@pytest.fixture
def server() -> Iterator[ThreadingHTTPServer]:
    running = model_server.create(key=KEY)
    threading.Thread(target=running.serve_forever, daemon=True).start()
    yield running
    running.shutdown()
    running.server_close()


def handler(server: ThreadingHTTPServer) -> Any:
    return server.RequestHandlerClass


def connection(server: ThreadingHTTPServer, **changes: Any) -> dict[str, Any]:
    url = f"http://127.0.0.1:{server.server_port}/v1"
    return {"preset": "openai-compatible", "base_url": url, "api_key": KEY, **changes}


FREE = {"input_usd_per_mtok": "0", "output_usd_per_mtok": "0", "basis": "free"}
PAID = {"input_usd_per_mtok": "2", "output_usd_per_mtok": "4"}


async def create(t: Tenant, server: ThreadingHTTPServer, expect: int = 201, **body: Any) -> Any:
    models = body.pop("models", [{"upstream_id": "demo-chat", "price": PAID}])
    saved = {**connection(server), "name": "Local Lab", "models": models, **body}
    made = await t.call("POST", "/providers", expect, json=saved)
    await t.load_providers()
    return made


async def test_setup_from_check_to_first_request(tenant: Tenant, server: ThreadingHTTPServer):
    before = await tenant.call("GET", "/routing/policies")
    found = await tenant.call("POST", "/providers/validate", json=connection(server))
    assert found["ok"] and found["status"] == "healthy" and not found["billable"]
    assert [s["state"] for s in found["steps"]] == ["passed"] * 5
    offered = {m["id"]: m for m in found["models"]}
    assert set(offered) == set(model_server.MODELS)
    chat = offered["demo-chat"]
    # Stated by the server, assumed by Relay, and unknown so off.
    assert chat["capabilities"]["context_window"] == 32_768
    assert chat["sources"]["context_window"]["source"] == "discovery"
    assert chat["capabilities"]["supports_tools"] is False
    assert chat["sources"]["supports_tools"]["source"] == "unknown"
    assert chat["price"] is None and any("price" in w for w in chat["warnings"])
    assert offered["demo-embed"]["kind"] == "embedding"
    assert KEY not in json.dumps(found)

    await create(tenant, server)
    row = tenant.providers["local-lab"]
    assert row["is_local"] and row["credential_hint"] == "…-key" and row["preset"]
    assert row["discovery"]["available"] == len(model_server.MODELS)  # kept from the check
    assert await tenant.call("GET", "/routing/policies") == before
    if ENGINE == "rust":
        r = await tenant.chat("local-lab/demo-chat")
        assert r.status_code == 200, r.text
        assert r.json()["choices"][0]["message"]["content"].startswith("[simulated demo-chat]")
        ((path, sent),) = handler(server).seen
        assert path == "/v1/chat/completions" and sent["max_tokens"] == 300
        assert (await tenant.request(r))["cost_micro"] > 0
    else:
        r = await tenant.chat("local-lab/demo-chat")
        error = r.json()["error"]
        assert r.status_code == 503 and "RELAY_GATEWAY_ENGINE=rust" in error["message"]
        assert "retry-after" not in r.headers  # trying again would not help
        # A policy goes on with the models this engine can call, and records why.
        await tenant.policy(models=["demo-chat", "sim-gpt-small"], strategy="priority")
        r = await tenant.chat()
        assert r.status_code == 200, r.text
        tried = {
            c["model"]: c["excluded"] for c in (await tenant.request(r))["routing"]["candidates"]
        }
        assert tried == {"sim-gpt-small": None, "demo-chat": "engine_unsupported"}
        assert handler(server).seen == []


@pytest.mark.parametrize(
    ("changes", "status", "failed_step"),
    [
        ({"api_key": "wrong-key-000"}, "invalid_credentials", 1),
        ({"base_url": "http://127.0.0.1:1/v1"}, "unreachable", 0),
        ({"base_url": "{url}/nowhere"}, "unsupported_protocol", 2),
    ],
)
async def test_failed_checks_say_what_to_do(tenant, server, changes, status, failed_step):
    url = f"http://127.0.0.1:{server.server_port}"
    changes = {k: v.replace("{url}", url) for k, v in changes.items()}
    found = await tenant.call("POST", "/providers/validate", json=connection(server, **changes))
    assert found["status"] == status and found["remedy"] and not found["listed"]
    states = [s["state"] for s in found["steps"]]
    assert states.index("failed") == failed_step and "skipped" in states


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"base_url": "https://evil.example/v1"}, "host_not_allowed"),
        ({"base_url": "http://169.254.169.254/latest"}, "host_not_allowed"),
        ({"base_url": "http://api.openai.com/v1"}, "https_required"),
        ({"base_url": "ftp://localhost"}, "invalid_url"),
        ({"base_url": "https://api.openai.com/v1", "auth": "none", "api_key": None},
         "credential_required"),
        ({"preset": "nope"}, "invalid_request"),
        ({"preset": "groq", "options": {"stream_usage": True}}, "invalid_request"),
        ({"preset": "groq", "auth": "none"}, "invalid_request"),
        ({"options": {"surprise": 1}}, "validation_error"),
    ],
)  # fmt: skip
async def test_connections_outside_the_policy_are_refused(tenant, server, changes, code):
    body = connection(server, **changes)
    for path, extra in (("/providers/validate", {}), ("/providers", {"name": "x"})):
        r = await tenant.http.post(tenant.path(path), json={**body, **extra})
        assert r.status_code in (400, 422) and r.json()["error"]["code"] == code, r.text
    assert handler(server).seen == []


async def test_deployments_have_their_own_names(tenant: Tenant, server: ThreadingHTTPServer):
    # Two submissions at once, as from a double click.
    body = {**connection(server), "name": "Twin", "slug": "twin", "models": []}
    url = tenant.path("/providers")
    pair = await asyncio.gather(*(tenant.http.post(url, json=body) for _ in range(2)))
    assert sorted(r.status_code for r in pair) == [201, 409]
    again = await create(tenant, server, name="Twin", models=[])
    assert again["slug"] == "twin-2"
    second = {"preset": "openai", "name": "OpenAI Secondary", "api_key": "sk-disposable-22"}
    models = [{"upstream_id": "gpt-6-luna"}]
    made = await tenant.call("POST", "/providers", 201, json={**second, "models": models})
    await tenant.load_providers()
    model = tenant.providers[made["slug"]]["models"][0]
    assert model["price"]["long_context_threshold"] and model["supports_tools"]
    assert model["capability_sources"]["supports_tools"]["source"] == "documentation"
    r = await tenant.http.post(url, json={**body, "slug": "relay"})
    assert r.status_code == 409


async def test_only_administrators_configure(app, tenant: Tenant, server: ThreadingHTTPServer):
    made = await create(tenant, server)
    other = await sign_up(app)
    for method, path in (
        ("POST", "discover"), ("GET", "changes"), ("GET", "diagnostics"), ("GET", "activity"),
        ("GET", "available-models"), ("POST", "test"),
    ):  # fmt: skip
        await other.call(method, f"/providers/{made['id']}/{path}", 404)
    await other.call("DELETE", f"/providers/{made['id']}", 404)
    text = json.dumps(await tenant.call("GET", "/audit")) + json.dumps(
        await tenant.call("GET", "/providers"), default=str
    )
    assert KEY not in text and "provider.created" in text


async def age_discovery(container: Container, provider_id: str) -> None:
    """Lets the time between two refreshes pass."""
    async with container.db.tx() as db:
        row = await db.get_one(Provider, provider_id)
        row.discovery_attempted_at = datetime.now(UTC) - timedelta(hours=2)


async def test_discovery_previews_and_changes_nothing(
    tenant: Tenant, server: ThreadingHTTPServer, container: Container
):
    models = [
        {"upstream_id": "demo-chat", "price": PAID, "context_window": 16_000},
        {"upstream_id": "demo-large", "price": PAID},
        {"upstream_id": "house-model", "provider_model": "demo-slow", "price": PAID},
    ]
    await tenant.call("POST", "/providers/validate", json=connection(server))
    made = await create(tenant, server, models=models)
    path = f"/providers/{made['id']}"
    ids = {m["upstream_id"]: m["id"] for m in tenant.providers["local-lab"]["models"]}
    await tenant.policy(models=["demo-large", "sim-claude-small"], strategy="priority")

    offered = handler(server).models
    del offered["demo-large"]
    offered["demo-new"] = {"context_length": 4096, "type": "chat"}
    for name in ("demo-chat", "demo-slow"):
        offered[name] = {"context_length": 65_536, "type": "chat"}
    await tenant.call("POST", f"{path}/discover", 429)  # the setup just did
    await age_discovery(container, made["id"])
    changes = (await tenant.call("POST", f"{path}/discover"))["changes"]
    assert [m["id"] for m in changes["new"]] == ["demo-new"]
    (gone,) = changes["missing"]
    assert gone["model"] == "demo-large" and gone["policies"] == ["relay/auto"]
    assert "relay/auto" in gone["impact"]
    changed = {c["model"]: c["fields"] for c in changes["changed"]}
    # An administrator's value is reported but not up for replacement.
    assert [(f["proposed"], f["applies"]) for f in changed["demo-chat"]] == [(65_536, False)]
    assert [(f["proposed"], f["applies"]) for f in changed["house-model"]] == [(65_536, True)]

    await tenant.load_providers()
    now = {m["upstream_id"]: m for m in tenant.providers["local-lab"]["models"]}
    assert now["house-model"]["context_window"] == 32_768, "nothing is applied by itself"
    assert now["demo-large"]["state"] == "unavailable" and now["demo-large"]["enabled"]
    assert "demo-new" not in now
    applied = await tenant.call(
        "POST", f"{path}/changes/apply", json={"model_ids": list(ids.values())}
    )
    assert [a["model"] for a in applied["applied"]] == ["house-model"]
    listed = await tenant.call("GET", f"{path}/available-models?search=demo")
    states = {m["id"]: m["state"] for m in listed["models"]}
    assert states["demo-large"] == "unavailable" and states["demo-new"] == "discovered"
    assert states["demo-slow"] == "enabled"


async def test_importing_changes_no_policy_and_no_restricted_key(
    tenant: Tenant, server: ThreadingHTTPServer
):
    await create(tenant, server)
    policies = await tenant.call("GET", "/routing/policies")
    narrow = await tenant.new_key(allowed_models=["relay/auto"])
    path = f"/providers/{tenant.providers['local-lab']['id']}/import"
    models = [{"upstream_id": "demo-large"}, {"upstream_id": "demo-slow", "price": PAID}]
    await tenant.call("POST", path, 201, json={"models": models})
    assert await tenant.call("GET", "/routing/policies") == policies
    r = await tenant.chat("local-lab/demo-slow", key=narrow["key"])
    assert r.status_code == 403, r.text
    # Without a price it cannot be called by name either.
    r = await tenant.chat("local-lab/demo-large")
    assert r.status_code == 503 and handler(server).seen == []


async def test_a_failed_discovery_keeps_the_last_result(
    tenant: Tenant, server: ThreadingHTTPServer, container: Container
):
    await tenant.call("POST", "/providers/validate", json=connection(server))
    made = await create(tenant, server, discovery_interval_minutes=60)
    await age_discovery(container, made["id"])
    handler(server).key = "rotated"
    await refresh_models(container)
    await tenant.load_providers()
    row = tenant.providers["local-lab"]
    assert row["discovery"]["status"] == "failed" and row["discovery"]["discovered_at"]
    assert "Incorrect API key" in row["discovery"]["error"]
    assert row["discovery"]["available"] == len(model_server.MODELS)
    assert row["models"][0]["state"] == "enabled"


async def test_one_unreadable_credential_does_not_stop_the_others(
    tenant: Tenant, server: ThreadingHTTPServer, container: Container
):
    await tenant.call("POST", "/providers/validate", json=connection(server))
    made = await create(tenant, server, discovery_interval_minutes=60)
    await age_discovery(container, made["id"])
    handler(server).key = "rotated"  # the good one now fails, which is a result of its own
    async with container.db.tx() as db:
        await db.execute(
            update(Provider)
            .where(Provider.id == UUID(tenant.providers["openai"]["id"]))
            .values(enabled=True, discovery_interval_minutes=60, credential_ciphertext="broken")
        )
    await refresh_models(container)
    await tenant.load_providers()
    assert tenant.providers["local-lab"]["discovery"]["status"] == "failed"


async def test_capability_overrides_win_and_can_be_undone(
    tenant: Tenant, server: ThreadingHTTPServer
):
    await tenant.call("POST", "/providers/validate", json=connection(server))
    made = await create(tenant, server)
    model = tenant.providers["local-lab"]["models"][0]
    path = f"/providers/{made['id']}/models/{model['id']}"

    async def field(name: str) -> tuple[Any, str]:
        await tenant.load_providers()
        m = tenant.providers["local-lab"]["models"][0]
        return m[name], m["capability_sources"][name]["source"]

    await tenant.call("PATCH", path, json={"context_window": 1000, "supports_tools": True})
    assert await field("context_window") == (1000, "admin")
    assert await field("supports_tools") == (True, "admin")
    await tenant.call("PATCH", path, json={"reset": ["context_window", "supports_tools"]})
    assert await field("context_window") == (32_768, "discovery")
    assert await field("supports_tools") == (False, "unknown")
    changes = [a for a in await tenant.call("GET", f"/providers/{made['id']}/activity")
               if a["action"] == "model.updated"]  # fmt: skip
    assert changes[1]["details"]["previous"] == {"context_window": 32_768, "supports_tools": False}


@rust_only
async def test_features_are_refused_until_stated(tenant: Tenant, server: ThreadingHTTPServer):
    made = await create(tenant, server)
    model = tenant.providers["local-lab"]["models"][0]
    tool = {"type": "function", "function": {"name": "look", "parameters": {"type": "object"}}}
    ask = {"tools": [tool], "tool_choice": "required"}
    refused = await tenant.chat("local-lab/demo-chat", **ask)
    assert refused.status_code == 400 and handler(server).seen == []
    await tenant.call(
        "PATCH", f"/providers/{made['id']}/models/{model['id']}",
        json={"supports_tools": True, "supports_tool_choice": True},
    )  # fmt: skip
    r = await tenant.chat("local-lab/demo-chat", **ask)
    assert r.json()["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "look"
    (candidate,) = (await tenant.request(r))["routing"]["candidates"]
    assert candidate["capabilities"]["supports_tools"] == {"available": True, "source": "admin"}
    assert candidate["deployment"] == "Local Lab"


async def test_prices(tenant: Tenant, server: ThreadingHTTPServer):
    models = [
        {"upstream_id": "demo-chat"},
        {"upstream_id": "demo-large", "price": FREE},
        {"upstream_id": "demo-slow", "price": {**PAID, "basis": "maximum"}},
    ]
    made = await create(tenant, server, models=models)
    rows = {m["upstream_id"]: m for m in tenant.providers["local-lab"]["models"]}
    assert rows["demo-chat"]["price"] is None, "unknown is not zero"
    assert rows["demo-large"]["price"]["basis"] == "free"
    warnings = (await tenant.call("GET", f"/providers/{made['id']}/diagnostics"))["warnings"]
    assert "no_price" in {w["code"] for w in warnings}
    prices = f"/providers/{made['id']}/models/{rows['demo-chat']['id']}/prices"
    past = {**PAID, "effective_from": "2020-01-01T00:00:00Z"}
    for bad in ({**PAID, "basis": "free"}, {**FREE, "basis": "maximum"}, past):
        await tenant.call("POST", prices, 422, json=bad)
    await tenant.call("POST", prices, 201, json=PAID)
    later = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    dearer = {"input_usd_per_mtok": "9", "output_usd_per_mtok": "9", "effective_from": later}
    await tenant.call("POST", prices, 201, json=dearer)
    history = await tenant.call("GET", prices)
    assert [(p["version"], p["current"]) for p in history] == [(2, False), (1, True)]
    if ENGINE == "rust":
        free = await tenant.request(await tenant.chat("local-lab/demo-large"))
        assert (free["cost_micro"], free["cost_status"]) == (0, "metered")
        capped = await tenant.request(await tenant.chat("local-lab/demo-slow", max_tokens=2))
        assert capped["cost_status"] == "estimated" and capped["cost_micro"] > 0
        paid = await tenant.request(await tenant.chat("local-lab/demo-chat"))
        used = paid["ledger"][0]
        assert used["cost_micro"] == used["input_tokens"] * 2 + used["output_tokens"] * 4


async def test_a_price_takes_effect_without_another_change(
    tenant: Tenant, container: Container, server: ThreadingHTTPServer
):
    """The cached configuration ends when a price that was entered in advance starts."""
    provider = tenant.providers["openai-sim"]
    model = next(m for m in provider["models"] if m["upstream_id"] == "sim-gpt-small")
    soon = (datetime.now(UTC) + timedelta(seconds=1.5)).isoformat()
    await tenant.call(
        "POST", f"/providers/{provider['id']}/models/{model['id']}/prices", 201,
        json={"input_usd_per_mtok": "50000", "output_usd_per_mtok": "50000",
              "effective_from": soon},
    )  # fmt: skip
    ref = f"openai-sim/{model['upstream_id']}"
    before = await tenant.request(await tenant.chat(ref))
    await asyncio.sleep(1.6)
    r = await tenant.chat(ref)
    assert r.status_code == 200, r.text
    after = await tenant.request(r)
    assert after["cost_micro"] > 1000 * max(1, before["cost_micro"])


async def test_deleting_a_deployment(tenant: Tenant, server: ThreadingHTTPServer):
    made = await create(tenant, server)
    path = f"/providers/{made['id']}"
    r = await tenant.chat("local-lab/demo-chat")
    await tenant.policy(models=["demo-chat", "sim-claude-small"])
    refused = await tenant.http.delete(tenant.path(path))
    assert refused.status_code == 409 and "relay/auto" in refused.text
    await tenant.policy(models=["sim-claude-small"])
    await tenant.call("DELETE", path, 204)
    await tenant.load_providers()
    assert "local-lab" not in tenant.providers
    if ENGINE == "rust":
        assert (await tenant.request(r))["ledger"][0]["provider"] == "local-lab"


async def test_diagnosis_follows_checks(
    tenant: Tenant, server: ThreadingHTTPServer, container: Container
):
    made = await create(tenant, server, health_interval_seconds=3600)

    async def diagnosis() -> tuple[str, str]:
        await tenant.load_providers()
        row = tenant.providers["local-lab"]
        return row["status"], row["diagnosis"]["status"]

    assert await diagnosis() == ("unknown", "unknown")
    await check_health(container)
    assert await diagnosis() == ("healthy", "healthy")
    handler(server).key = "rotated"
    await check_health(container)  # not due for an hour
    assert await diagnosis() == ("healthy", "healthy")
    result = await tenant.call("POST", f"/providers/{made['id']}/test")
    assert not result["ok"] and result["status"] == "invalid_credentials"
    assert await diagnosis() == ("down", "invalid_credentials")
    # Correcting the key is all it takes.
    credential = f"/providers/{made['id']}/credential"
    await tenant.call("PUT", credential, json={"api_key": "rotated-key"})
    handler(server).key = "rotated-key"
    assert (await tenant.call("POST", f"/providers/{made['id']}/test"))["ok"]
    assert await diagnosis() == ("healthy", "healthy")
    await tenant.call("PATCH", f"/providers/{made['id']}", json={"enabled": False})
    assert await diagnosis() == ("disabled", "disabled")


async def test_moving_a_deployment_drops_its_key(tenant: Tenant, server: ThreadingHTTPServer):
    made = await create(tenant, server)
    path = f"/providers/{made['id']}"
    await tenant.call("PATCH", path, json={"base_url": "https://api.openai.com/v1"})
    await tenant.load_providers()
    row = tenant.providers["local-lab"]
    assert row["credential_hint"] is None and not row["is_local"]
    assert row["discovery"]["available"] == 0
    await tenant.call("PATCH", path, 400, json={"auth": "none"})


async def test_checks_are_limited(tenant: Tenant, server, monkeypatch):
    from app.services import deployments

    # The limit counts per minute of the clock, so the clock stands still here.
    class Clock(datetime):
        moment = datetime.now(UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.moment.astimezone(tz)

    monkeypatch.setattr(deployments, "datetime", Clock)

    async def check() -> int:
        body = connection(server, api_key="wrong-key-000")
        r = await tenant.http.post(tenant.path("/providers/validate"), json=body)
        return r.status_code

    allowed = deployments._CHECKS_PER_MINUTE
    codes = [await check() for _ in range(allowed + 5)]
    assert codes == [200] * allowed + [429] * 5
    Clock.moment += timedelta(minutes=1)
    assert await check() == 200


async def test_models_added_by_hand_do_what_they_did_in_0_2_0(tenant: Tenant):
    """Capabilities that 0.2.0 did not tell apart must not disappear from its providers."""
    chat = {"context_window": 8192, "max_output_tokens": 1024, "supports_tools": True}
    price = {"input_usd_per_mtok": "0", "output_usd_per_mtok": "0"}
    for slug, kind, also in (
        ("ollama", "chat", {"streaming_tools", "strict"}),
        ("ollama", "embedding", {"dimensions"}),
        ("openai", "chat", {"streaming_tools", "parallel_tools", "strict"}),
        ("openai", "embedding", {"dimensions"}),
        ("anthropic", "chat", {"streaming_tools", "parallel_tools", "strict"}),
    ):
        name = f"by-hand-{kind}"
        body = {"upstream_id": name, "display_name": name, "kind": kind, "price": price,
                **(chat if kind == "chat" else {"context_window": 8192})}  # fmt: skip
        path = f"/providers/{tenant.providers[slug]['id']}/models"
        await tenant.call("POST", path, 201, json=body)
        await tenant.load_providers()
        (model,) = [m for m in tenant.providers[slug]["models"] if m["upstream_id"] == name]
        assert all(model[f"supports_{c}"] for c in also), (slug, kind)


async def test_catalogued_models_keep_their_abilities(tenant: Tenant):
    models = {m["upstream_id"]: m for p in tenant.providers.values() for m in p["models"]}
    for name in ("gpt-6-luna", "claude-opus-5-6", "sim-gpt-small"):
        for c in ("tools", "streaming_tools", "parallel_tools", "strict"):
            assert models[name][f"supports_{c}"], (name, c)
    assert models["text-embedding-3-small"]["supports_dimensions"]
