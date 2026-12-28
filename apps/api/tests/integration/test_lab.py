"""Failover Lab: every scenario runs the real pipeline and stays in its sandbox."""

import asyncio
import json

import httpx
import pytest

from app.services.lab import SCENARIOS
from tests.conftest import ENGINE, Tenant

pytestmark = pytest.mark.integration


async def outcome(t: Tenant, name: str):
    run = await t.call("POST", f"/lab/scenarios/{name}")
    details = [await t.call("GET", f"/lab/requests/{r['request_id']}") for r in run["results"]]
    return run["results"], details


EXPECTED = {
    "normal": (["success"], ["openai-sim"], 0),
    "primary_timeout": (["success"], ["anthropic-sim"], 1),
    "primary_500": (["success"], ["anthropic-sim"], 1),
    "rate_limited": (["success"], ["anthropic-sim"], 1),
    "high_latency": (["success"], ["openai-sim"], 0),
    "multiple_failures": (["success"], ["ollama-sim"], 2),
    "budget_exhausted": (["budget_rejected"], [None], 0),
    "mid_stream": (["interrupted"], ["openai-sim"], 0),
    "vision_incompatible": (["success"], ["anthropic-sim"], 0),
    "vision_nowhere": (["rejected"], [None], 0),
    "responses_fallback": (["success"], ["anthropic-sim"], 1),
    "responses_interrupted": (["interrupted"], ["openai-sim"], 0),
}


@pytest.mark.parametrize("name", EXPECTED)
async def test_single_request_scenarios(tenant: Tenant, name: str):
    if SCENARIOS[name].rust_only and ENGINE != "rust":
        await tenant.call("POST", f"/lab/scenarios/{name}", 501)
        assert name not in {s["id"] for s in (await tenant.call("GET", "/lab"))["scenarios"]}
        return
    statuses, providers, fallbacks = EXPECTED[name]
    _, details = await outcome(tenant, name)
    assert [d["status"] for d in details] == statuses
    assert [d["provider"] for d in details] == providers
    assert details[0]["fallback_count"] == fallbacks


@pytest.mark.skipif(ENGINE != "rust", reason="images and Responses are served by Rust")
async def test_images_and_responses_in_the_lab(tenant: Tenant):
    [result], [skipped] = await outcome(tenant, "vision_incompatible")
    assert result["ok"] and len(skipped["attempts"]) == 1
    excluded = {c["provider"]: c["excluded"] for c in skipped["routing"]["candidates"]}
    assert excluded["openai-sim"] == "no_vision" and excluded["anthropic-sim"] is None
    assert skipped["params"]["image_count"] == 1
    [result], [refused] = await outcome(tenant, "vision_nowhere")
    assert result["code"] == "no_compatible_model" and refused["attempts"] == []
    [result], [fallen] = await outcome(tenant, "responses_fallback")
    assert result["ok"] and fallen["params"]["upstream_api"] == "chat"
    [result], [broken] = await outcome(tenant, "responses_interrupted")
    assert result["code"] == "stream_interrupted" and broken["cost_status"] == "estimated"
    # The next scenario starts with what the models can really do.
    _, [normal] = await outcome(tenant, "normal")
    assert normal["provider"] == "openai-sim"


async def test_recovery(tenant: Tenant):
    _, details = await outcome(tenant, "recovery")
    assert [d["provider"] for d in details] == ["anthropic-sim", "openai-sim"]


async def test_breaker_opens(tenant: Tenant):
    _, details = await outcome(tenant, "breaker_open")
    assert details[0]["attempts"][0]["provider"] == "openai-sim"
    assert [a["provider"] for a in details[-1]["attempts"]] == ["anthropic-sim"]
    state = await tenant.call("GET", "/lab")
    assert state["providers"][0]["breaker"] == "open"


async def test_breaker_recovers(tenant: Tenant):
    _, details = await outcome(tenant, "breaker_recovery")
    assert details[-1]["provider"] == "openai-sim"
    assert any(a["is_probe"] for d in details for a in d["attempts"])
    state = await tenant.call("GET", "/lab")
    assert state["providers"][0]["breaker"] == "closed"


async def test_rate_limit_and_cache(tenant: Tenant):
    results, _ = await outcome(tenant, "rate_limit_exhausted")
    assert [r["ok"] for r in results] == [True] * 3 + [False] * 3
    _, details = await outcome(tenant, "cache_hit")
    assert [d["cache_status"] for d in details] == ["miss", "hit"]
    assert details[1]["attempts"] == []


def test_every_scenario_is_covered():
    others = {"recovery", "breaker_open", "breaker_recovery", "rate_limit_exhausted", "cache_hit"}
    assert set(SCENARIOS) == set(EXPECTED) | others


async def test_sandbox_is_isolated(tenant: Tenant):
    await tenant.call("POST", "/lab/scenarios/primary_500")
    assert (await tenant.call("GET", "/requests"))["items"] == []
    overview = await tenant.call("GET", "/analytics/overview?range=1h")
    assert overview["current"]["requests"] == 0 and overview["current"]["cost_micro"] == 0
    assert (await tenant.chat()).headers["x-relay-fallback-count"] == "0"
    lab_id = (await tenant.call("GET", "/lab"))["lab_team_id"]
    assert (await tenant.http.get(f"/api/teams/{lab_id}/requests")).status_code == 404
    teams = (await tenant.http.get("/api/auth/me")).json()["teams"]
    assert lab_id not in [t["id"] for t in teams]
    await tenant.call("POST", "/lab/fault", 400, json={"provider": "openai", "mode": "http_500"})


async def test_events_stream_over_sse(tenant: Tenant, server: str):
    await tenant.call("GET", "/lab")
    seen: list[dict] = []
    ids: list[str] = []
    cookies = dict(tenant.http.cookies)
    async with httpx.AsyncClient(cookies=cookies, timeout=20) as http:
        url = f"{server}{tenant.path('/lab/events')}"
        async with http.stream("GET", url) as r:
            assert r.headers["content-type"].startswith("text/event-stream")
            lines = r.aiter_lines()
            await anext(lines)
            task = asyncio.create_task(tenant.call("POST", "/lab/scenarios/primary_500"))
            async for line in lines:
                if line.startswith("id: "):
                    ids.append(line[4:])
                if line.startswith("data: "):
                    seen.append(json.loads(line[6:]))
                    if seen[-1].get("stage") == "settled":
                        break
            await task
        stages = [e.get("stage") for e in seen]
        assert stages.index("attempt_failed") < stages.index("fallback") < stages.index("response")
        # Reconnecting with Last-Event-ID replays what was missed, without duplicates.
        async with http.stream("GET", url, headers={"Last-Event-ID": ids[0]}) as r:
            async for line in r.aiter_lines():
                if line.startswith("id: "):
                    assert line[4:] == ids[1]
                    break


async def test_continuous_traffic_can_be_paused(tenant: Tenant):
    await tenant.call("POST", "/lab/traffic", json={"rps": 10, "seconds": 30})
    await asyncio.sleep(1)
    assert (await tenant.call("GET", "/lab"))["traffic"]
    await tenant.call("DELETE", "/lab/traffic")
    await asyncio.sleep(0.5)
    count = len(await tenant.call("GET", "/lab/requests"))
    assert count >= 3
    await asyncio.sleep(0.5)
    assert len(await tenant.call("GET", "/lab/requests")) == count
    await tenant.call("POST", "/lab/reset")
