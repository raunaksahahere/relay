"""Simulations against real decisions of the gateway: they agree with it and touch nothing."""

import asyncio
import csv
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from sqlalchemy import func, insert, select, text, update

from app.models import (
    ApiKey,
    GatewayRequest,
    Simulation,
    SimulationRequest,
    TeamMember,
    UsageLedger,
)
from app.services import simulations as service
from tests.conftest import Tenant, only_rust, sign_up
from tests.contract.test_cli import CLI

pytestmark = [pytest.mark.integration, only_rust]
GPT, CLAUDE, LLAMA = (
    "openai-sim/sim-gpt-small",
    "anthropic-sim/sim-claude-small",
    "ollama-sim/sim-llama",
)
TOOL = {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}


async def saved(t: Tenant, alias: str = "relay/auto") -> dict[str, Any]:
    found = next(p for p in await t.call("GET", "/routing/policies") if p["alias"] == alias)
    return {k: v for k, v in found.items() if k not in ("id", "updated_at")}


async def begin(t: Tenant, expect: int = 201, **body: Any) -> dict[str, Any]:
    candidate = {**await saved(t), **body.pop("candidate", {})}
    return await t.call("POST", "/simulations", expect, json={"candidate": candidate, **body})


async def work(t: Tenant) -> None:
    await service.run_simulations(t.container, asyncio.Event())


async def simulate(t: Tenant, **body: Any) -> dict[str, Any]:
    made = await begin(t, **body)
    await work(t)
    found = await t.call("GET", f"/simulations/{made['id']}")
    assert found["status"] == "completed", found["stop_reason"]
    return found


async def rows(t: Tenant, found: dict[str, Any], show: str = "all") -> list[dict[str, Any]]:
    path = f"/simulations/{found['id']}/requests"
    return (await t.call("GET", path, params={"show": show, "limit": 200}))["items"]


async def mixed(t: Tenant) -> None:
    for body in (
        {},
        {"stream": True},
        {"tools": [TOOL]},
        {"tools": [TOOL], "tool_choice": "required", "parallel_tool_calls": False},
        {"response_format": {"type": "json_object"}},
        {"temperature": 0.2, "stop": ["x"]},
        {"messages": [{"role": "user", "content": "long " * 400}]},
    ):
        response = await t.chat(**body)
        assert response.status_code == 200, response.text


async def copies(t: Tenant, count: int, **changes: Any) -> None:
    """More of the latest request, with a charge for each."""
    columns = [c.name for c in GatewayRequest.__table__.columns]
    async with t.container.db.tx() as db:
        source = await db.scalar(
            select(GatewayRequest)
            .where(GatewayRequest.team_id == t.team_id)
            .order_by(GatewayRequest.created_at.desc())
            .limit(1)
        )
        assert source
        charge = await db.scalar(select(UsageLedger).where(UsageLedger.request_id == source.id))
        assert charge
        same = {c: getattr(source, c) for c in columns}
        paid = {c.name: getattr(charge, c.name) for c in UsageLedger.__table__.columns}
        ids = [uuid4() for _ in range(count)]
        at = [source.created_at - timedelta(minutes=i + 1) for i in range(count)]
        await db.execute(
            insert(GatewayRequest),
            [{**same, "id": i, "created_at": a, **changes} for i, a in zip(ids, at, strict=True)],
        )
        await db.execute(
            insert(UsageLedger),
            [
                {**paid, "id": uuid4(), "request_id": i, "created_at": a}
                for i, a in zip(ids, at, strict=True)
            ],
        )


async def everything(t: Tenant) -> tuple[Any, Any]:
    """All of Redis and all tables, except what a simulation is there to write."""
    redis = t.container.redis
    keys = sorted([k async for k in redis.scan_iter("*")])
    # A key may reach the end of its time between being listed and being read.
    store = {k: v for k in keys if (v := await redis.dump(k)) is not None}
    tables = {}
    async with t.container.db.sessions() as db:
        names = await db.scalars(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")
        )
        for name in names:
            if name not in ("simulations", "simulation_requests", "audit_logs"):
                query = f"SELECT md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), '')) FROM \"{name}\" t"
                tables[name] = await db.scalar(text(query))
    return store, tables


@pytest.mark.parametrize("strategy", ["priority", "lowest_cost", "lowest_latency", "balanced"])
async def test_the_replay_decides_as_the_gateway_did(ordered: Tenant, strategy: str):
    t = ordered
    # Latency is recorded to a tenth of a millisecond, so models closer than that may swap.
    for slug, ms in (("openai-sim", 12), ("anthropic-sim", 6), ("ollama-sim", 2)):
        await t.fault(slug, None, latency_ms=ms)
    await t.policy(strategy=strategy)
    await mixed(t)
    found = await simulate(t)
    report = found["report"]
    assert report["cohort"]["replayed"] == report["agreement"]["same"] == 7
    assert report["unknown"] == [] and report["changed"]["requests"] == 0
    assert report["cost"]["delta_micro"] == 0 and report["lost"]["requests"] == 0
    async with t.container.db.sessions() as db:
        logged = {
            r.id: r.routing
            for r in await db.scalars(
                select(GatewayRequest).where(GatewayRequest.team_id == t.team_id)
            )
        }
    for row in await rows(t, found):
        live = logged[UUID(row["request_id"])]["candidates"]
        order = sorted((c for c in live if c["rank"]), key=lambda c: c["rank"])
        assert row["baseline"]["ranked"] == [f"{c['provider']}/{c['model']}" for c in order]
        why = {f"{c['provider']}/{c['model']}": c["excluded"] for c in live if c["excluded"]}
        assert {k: v[0] for k, v in row["baseline"]["excluded"].items()} == why
        assert row["baseline"] == row["candidate"]
        # The charge itself, because the same model with the same tokens costs the same.
        assert row["baseline"]["cost_micro"] == row["observed"]["cost_micro"]


async def test_nothing_else_is_read_or_written(ordered: Tenant):
    t = ordered
    canary = "canary-7f3a"
    await t.policy(strategy="weighted_round_robin")
    for _ in range(3):
        await t.chat(messages=[{"role": "user", "content": canary}])
    await asyncio.sleep(0.3)  # the last requests are still settling
    made = await begin(
        t,
        candidate={"strategy": "lowest_cost"},
        scenario={"signals": "current", "outages": ["openai-sim"], "price_percent": {CLAUDE: 50}},
    )
    # A provider that was called would fail, and be seen in the attempts.
    for slug in ("openai-sim", "anthropic-sim", "ollama-sim"):
        await t.fault(slug, "server_error")
    before = await everything(t)
    await work(t)
    after = await everything(t)
    assert before[1] == after[1]
    # A key may have reached the end of its own time. None is new and none is different.
    assert after[0].keys() <= before[0].keys()
    assert {k for k in after[0] if before[0][k] != after[0][k]} == set()
    found = await t.call("GET", f"/simulations/{made['id']}")
    assert found["status"] == "completed"
    assert canary not in json.dumps([found, await rows(t, found)])


async def test_refusing_requests_is_not_a_saving(ordered: Tenant):
    t = ordered
    await mixed(t)
    policy = await saved(t)
    only_streams = [{**policy["rules"][0], "conditions": {"stream": True}}]
    report = (await simulate(t, candidate={"rules": only_streams}))["report"]
    assert report["routable"] == {
        "both": 1, "only_baseline": 6, "only_candidate": 0, "neither": 0,
    }  # fmt: skip
    assert report["lost"]["requests"] == 6 and report["lost"]["observed_micro"] > 0
    assert report["lost"]["reasons"] == [{"code": "condition", "requests": 6, "capability": False}]
    assert report["cost"]["matched"] == 1 and report["cost"]["delta_micro"] == 0

    nobody = (await simulate(t, candidate={"rules": []}))["report"]
    assert nobody["lost"]["share"] == 1
    assert nobody["cost"]["delta_micro"] is None is nobody["cost"]["baseline_micro"]


async def test_a_cheaper_policy_and_what_it_cannot_do(ordered: Tenant):
    t = ordered
    await t.policy(models=["sim-gpt-small"])
    await mixed(t)
    ids = {m["upstream_id"]: m["id"] for p in t.providers.values() for m in p["models"]}
    found = await simulate(t, candidate={"rules": [{"model_id": ids["sim-llama"]}]})
    report = found["report"]
    changed = await rows(t, found, "changed")
    assert report["changed"]["requests"] == len(changed) == 7
    # Models that were not candidates then have no recorded signals, which is said.
    assert {"fact": f"signals of {LLAMA}", "requests": 7} in report["unknown"]
    # The local model costs nothing, so the matched requests save what they cost.
    cost = report["cost"]
    assert cost["candidate_micro"] == 0 and cost["delta_micro"] == -cost["baseline_micro"] < 0
    lost = await rows(t, found, "lost")
    assert len(lost) == report["lost"]["requests"]
    assert all(r["candidate"]["excluded"][LLAMA][1] for r in lost)
    assert report["observed"]["cost_micro"] == cost["baseline_micro"] + sum(
        r["observed"]["cost_micro"] for r in lost
    )


async def test_outage_prices_and_budget(ordered: Tenant):
    t = ordered
    await t.chat()
    await copies(t, 39)
    down = (await simulate(t, scenario={"outages": ["openai-sim"]}))["report"]
    assert [c["model"] for c in down["candidate"]["choices"]] == [CLAUDE]
    assert down["agreement"]["share"] == 0

    base = (await simulate(t))["report"]["cost"]["baseline_micro"]
    doubled = (await simulate(t, scenario={"price_percent": {GPT: 200}}))["report"]
    # Each charge is rounded up on its own.
    assert 2 * base - 40 <= doubled["cost"]["baseline_micro"] <= 2 * base
    assert doubled["observed"]["cost_micro"] == base

    limit = f"{base / 2 / 1_000_000:.6f}"
    spent = (await simulate(t, scenario={"budget_usd": limit}))["report"]["budget"]
    assert spent["baseline"] == spent["candidate"]
    assert spent["baseline"]["refused"] == 20 and spent["baseline"]["reached_at"]


async def test_answers_of_other_lengths_are_a_scenario(ordered: Tenant):
    """Only models that did not write the answer are varied, and only if asked."""
    t = ordered
    await t.chat()
    await copies(t, 39)
    assert (await simulate(t))["report"]["sensitivity"] is None
    ids = {m["upstream_id"]: m["id"] for p in t.providers.values() for m in p["models"]}
    other = {"rules": [{"model_id": ids["sim-claude-small"]}]}
    found = await simulate(t, candidate=other, scenario={"output_percent": 20})
    less, same, more = found["report"]["sensitivity"]
    assert [s["output_percent"] for s in (less, same, more)] == [80, 100, 120]
    assert less["baseline_micro"] == same["baseline_micro"] == more["baseline_micro"]
    assert less["candidate_micro"] < same["candidate_micro"] < more["candidate_micro"]
    assert same["delta_micro"] == found["report"]["cost"]["delta_micro"]
    for wrong in (0, 101, "x"):
        await begin(t, 422, scenario={"output_percent": wrong})


async def test_weights_are_shares_and_the_seed_decides(ordered: Tenant):
    t = ordered
    await t.chat()
    await copies(t, 1199)
    policy = await saved(t)
    rules = [{**policy["rules"][0], "weight": 70}, {**policy["rules"][1], "weight": 30}]
    weighted = {"strategy": "weighted_round_robin", "rules": rules}

    async def run(**body: Any) -> tuple[Any, Any]:
        found = await simulate(t, candidate=weighted, sample=1000, **body)
        shares = {c["model"]: c["share"] for c in found["report"]["candidate"]["choices"]}
        return found, shares

    first, shares = await run()
    assert first["population"] == 1200 and first["sampled"] == 1000
    assert abs(shares[GPT] - 0.7) < 0.05
    assert first["report"]["cost"]["window_interval_micro"]
    again, _ = await run()
    assert again["cohort_digest"] == first["cohort_digest"]
    assert again["report"] == first["report"]
    other, _ = await run(seed="another")
    assert other["cohort_digest"] != first["cohort_digest"]


async def test_todays_permissions_count(ordered: Tenant):
    t = ordered
    gone, narrow, rotated = [await t.new_key() for _ in range(3)]
    for key in (gone, narrow, rotated):
        assert (await t.chat(key=key["key"])).status_code == 200
    await t.call("DELETE", f"/keys/{gone['id']}", 204)
    await t.call("POST", f"/keys/{rotated['id']}/rotate", 201, json={})
    async with t.container.db.tx() as db:
        await db.execute(
            update(ApiKey)
            .where(ApiKey.id == UUID(narrow["id"]))
            .values(allowed_models=["relay/fast"])
        )
    report = (await simulate(t))["report"]
    assert {e["reason"]: e["requests"] for e in report["cohort"]["excluded"]} == {
        "key_no_longer_valid": 1, "not_permitted_now": 1,
    }  # fmt: skip
    assert report["cohort"]["replayed"] == 1


async def test_what_an_earlier_release_did_not_keep(ordered: Tenant):
    t = ordered
    await t.chat(tools=[TOOL])
    async with t.container.db.tx() as db:
        row = await db.scalar(select(GatewayRequest).where(GatewayRequest.team_id == t.team_id))
        assert row
        params = {k: v for k, v in row.params.items() if k != "routing"}
        row.params = params
    await copies(t, 1, params={**params, "image_count": 1})
    await copies(t, 1, params={})
    await copies(t, 1, params=params, routing={})
    await copies(t, 1, params=params, cache_status="hit")
    report = (await simulate(t))["report"]
    assert {e["reason"] for e in report["cohort"]["excluded"]} == {
        "image_sizes_not_recorded", "size_not_recorded", "refused_before_routing",
        "answered_from_cache",
    }  # fmt: skip
    assert report["cohort"]["coverage"] == 0.2 and report["confidence"] == "insufficient"
    assert {u["fact"] for u in report["unknown"]} == {"strict_tools", "parallel_tools"}


async def test_a_changed_configuration_ends_it(ordered: Tenant):
    t = ordered
    await t.chat()
    made = await begin(t)
    await t.policy(strategy="lowest_cost")
    await work(t)
    found = await t.call("GET", f"/simulations/{made['id']}")
    assert (found["status"], found["stop_reason"]) == ("stopped", "configuration_changed")
    assert found["report"] is None


async def test_a_dead_worker_is_continued_and_a_cancelled_one_is_not(
    ordered: Tenant, monkeypatch: pytest.MonkeyPatch
):
    t = ordered
    await t.chat()
    await copies(t, 9)
    whole = await simulate(t)
    monkeypatch.setattr(service, "BATCH", 4)
    made = await begin(t)
    s = await service._begin(t.container, UUID(made["id"]))
    assert s
    assert await service._store(t.container, s, await service._batch(t.container, s) or [])
    # Decided, but gone before it was stored.
    assert len(await service._batch(t.container, s) or []) == 4
    assert (await t.call("GET", f"/simulations/{made['id']}"))["done"] == 4
    await work(t)
    found = await t.call("GET", f"/simulations/{made['id']}")
    assert found["status"] == "completed" and found["report"] == whole["report"]

    made = await begin(t)
    s = await service._begin(t.container, UUID(made["id"]))
    assert s
    batch = await service._batch(t.container, s) or []
    await t.call("DELETE", f"/simulations/{made['id']}", 409)
    await t.call("POST", f"/simulations/{made['id']}/cancel", 204)
    assert not await service._store(t.container, s, batch)
    await work(t)
    found = await t.call("GET", f"/simulations/{made['id']}")
    assert (found["status"], found["done"], found["report"]) == ("cancelled", 0, None)
    await t.call("POST", f"/simulations/{made['id']}/cancel", 409)
    await t.call("DELETE", f"/simulations/{made['id']}", 204)


async def test_limits_roles_and_expiry(ordered: Tenant):
    t = ordered
    await begin(t, 400)  # no request was sent yet
    await t.chat()
    assert (await begin(t, 400, scenario={"outages": ["nobody"]}))["error"]["param"] == "scenario"
    await begin(t, 400, scenario={"price_percent": {"openai-sim": 50}})
    await begin(t, 400, alias="relay/nobody")
    await begin(t, 422, start=datetime.now(UTC).isoformat())
    first = await begin(t)
    await begin(t)
    assert (await begin(t, 409))["error"]["code"] == "too_many_simulations"
    await work(t)

    async with t.container.db.tx() as db:
        mine = TeamMember.team_id == t.team_id
        await db.execute(update(TeamMember).where(mine).values(role="VIEWER"))
    await begin(t, 403)
    await t.call("GET", f"/simulations/{first['id']}")
    async with t.container.db.tx() as db:
        await db.execute(update(TeamMember).where(mine).values(role="OWNER"))
    waiting = await begin(t)
    async with t.container.db.tx() as db:
        await db.execute(update(TeamMember).where(mine).values(role="VIEWER"))
    await work(t)
    found = await t.call("GET", f"/simulations/{waiting['id']}")
    assert found["stop_reason"] == "author_lost_access"

    async with t.container.db.tx() as db:
        await db.execute(
            update(Simulation)
            .where(Simulation.id == UUID(first["id"]))
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    await t.call("GET", f"/simulations/{first['id']}", 404)
    await service.forget(t.container)
    async with t.container.db.sessions() as db:
        left = select(func.count()).where(SimulationRequest.simulation_id == UUID(first["id"]))
        assert await db.scalar(left) == 0


async def test_from_the_command_line(ordered: Tenant):
    t = ordered
    await t.chat()
    reader, runner = [
        {"Authorization": f"Bearer {(await t.new_key(scopes=s))['key']}"}
        for s in (["read"], ["read", "simulate"])
    ]
    path = "/api/client/simulations"
    body: dict[str, Any] = {"strategy": "lowest_cost", "days": 1}
    refused = await t.http.post(path, headers=reader, json=body)
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "scope_missing"
    made = await t.http.post(path, headers=runner, json=body)
    assert made.status_code == 201, made.text
    rule = {"model": LLAMA, "conditions": {"stream": True}}
    policy = {"alias": "relay/new", "strategy": "priority", "rules": [rule]}
    drafted = await t.http.post(path, headers=runner, json={"policy": policy})
    assert drafted.status_code == 201, drafted.text
    await work(t)
    ids = [r.json()["id"] for r in (made, drafted)]
    first, second = [
        (await t.http.get(f"{path}/{i}", headers=reader)).json()["report"] for i in ids
    ]
    assert first["changed"]["requests"] == 1 and second["lost"]["requests"] == 1
    rows = (await t.http.get(f"{path}/{ids[1]}/requests", headers=reader)).json()["items"]
    assert rows[0]["candidate"]["excluded"][LLAMA][0] == "condition"
    policy["rules"] = [{"model": "openai-sim/nothing"}]
    assert (await t.http.post(path, headers=runner, json={"policy": policy})).status_code == 400
    stopped = await t.http.post(f"{path}/{ids[0]}/cancel", headers=runner)
    assert stopped.status_code == 409
    async with t.container.db.tx() as db:
        await db.execute(
            update(TeamMember).where(TeamMember.team_id == t.team_id).values(role="VIEWER")
        )
    assert (await t.http.post(path, headers=runner, json=body)).status_code == 403


@pytest.mark.skipif(not CLI.exists(), reason="the CLI is not built")
async def test_the_program(ordered: Tenant, server: str, tmp_path: Path):
    t = ordered
    await mixed(t)
    key = (await t.new_key(scopes=["read", "simulate"]))["key"]
    document = await t.call("GET", "/policy")
    document["aliases"][0]["rules"] = [{"model": LLAMA}]
    alias = document["aliases"][0]["alias"]
    (tmp_path / "policy.json").write_text(json.dumps(document))

    async def relay(*args: str, expect: int = 0) -> str:
        process = await asyncio.create_subprocess_exec(
            CLI, *args, cwd=tmp_path, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={"HOME": str(tmp_path), "RELAY_URL": server, "RELAY_API_KEY": key},
        )  # fmt: skip
        out, err = await asyncio.wait_for(process.communicate(), 30)
        assert process.returncode == expect, (out, err)
        return (out or err).decode()

    made = json.loads(
        await relay(
            "--json", "simulate", "start", "--alias", alias, "--policy", "policy.json",
            "--price", f"{GPT}=150", "--budget", "1.5",
        )
    )  # fmt: skip
    await work(t)
    shown = await relay("simulate", "results", made["id"])
    assert "An estimate from past requests" in shown and LLAMA in shown
    assert "completed" in await relay("simulate", "status")
    assert "completed: 7 of 7" in await relay("simulate", "status", made["id"])
    assert LLAMA in await relay("simulate", "results", made["id"], "--show", "changed")
    assert "over" in await relay("simulate", "cancel", made["id"], expect=1)
    assert "not the ID" in await relay("simulate", "status", "../me", expect=1)


async def test_exports_and_other_teams(ordered: Tenant, app: FastAPI):
    t = ordered
    await mixed(t)
    found = await simulate(t, candidate={"strategy": "lowest_cost"})
    raw = await t.http.get(t.path(f"/simulations/{found['id']}/requests.csv"))
    lines = list(csv.DictReader(io.StringIO(raw.text)))
    assert len(lines) == 7 and {r["excluded"] for r in lines} == {""}
    assert lines[0]["observed_usd"] and lines[0]["candidate_model"]
    raw = await t.http.get(t.path(f"/simulations/{found['id']}/report.json"))
    assert raw.json()["report"] == found["report"] and raw.json()["seed"] == "relay"
    assert "attachment" in raw.headers["content-disposition"]
    page = await t.call("GET", f"/simulations/{found['id']}/requests", params={"limit": 3})
    assert [r["position"] for r in page["items"]] == [1, 2, 3] and page["next"] == 3
    assert (await t.call("GET", "/simulations"))[0]["strategy"] == "lowest_cost"

    other = await sign_up(app)
    await other.load_providers()
    for path in ("", "/requests", "/requests.csv", "/report.json"):
        await other.call("GET", f"/simulations/{found['id']}{path}", 404)
    # Another team's models cannot be tried either.
    theirs = await saved(t)
    await other.call("POST", "/simulations", 400, json={"candidate": theirs})


async def test_embeddings_do_not_move_to_other_vectors(ordered: Tenant):
    """A cheaper model whose vectors cannot be compared is not an alternative, nor a saving."""
    t = ordered
    await t.policy(models=["sim-embed", "sim-embed-local"], strategy="priority")
    for text_ in ("one", "two", "three"):
        response = await t.http.post(
            "/v1/embeddings", headers={"Authorization": f"Bearer {t.key}"},
            json={"model": "relay/auto", "input": text_},
        )  # fmt: skip
        assert response.headers["x-relay-model"] == "sim-embed"
    cheapest = await simulate(t, candidate={"strategy": "lowest_cost"})
    assert cheapest["report"]["changed"]["requests"] == 0
    out = await simulate(t, scenario={"outages": ["openai-sim"]})
    # The provider is down for both policies, so nobody is served: no loss of one, and no saving.
    assert out["report"]["routable"]["neither"] == 3
    reasons = {e["model"]: e["code"] for e in out["report"]["candidate"]["exclusions"]}
    assert reasons["ollama-sim/sim-embed-local"] == "other_vector_space"
    assert out["report"]["cost"]["delta_micro"] is None


async def test_the_same_simulation_twice_says_the_same(ordered: Tenant):
    await mixed(ordered)
    shares = [
        {**r, "weight": w} for r, w in zip((await saved(ordered))["rules"], (3, 2, 1), strict=True)
    ]
    body = {"candidate": {"strategy": "weighted_round_robin", "rules": shares}, "seed": "seven"}
    first, second = await simulate(ordered, **body), await simulate(ordered, **body)
    assert first["report"] == second["report"]
