"""Upgrading a database that already holds data."""

import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Callable

import asyncpg
import pytest

from tests.conftest import PG, ROOT

pytestmark = pytest.mark.integration

CASES = {
    ("mock", "sim-gpt-small"): (True, True, True, True),
    ("ollama", "anything"): (False, False, True, True),
    ("openai", "gpt-6-luna"): (True, True, True, True),
    ("openai", "gpt-6.2-sol"): (False, False, True, True),
    ("openai", "added-by-hand"): (False, False, False, False),
    ("anthropic", "claude-sonnet-5-6"): (True, False, False, True),
    ("anthropic", "claude-haiku-5-5"): (True, True, False, True),
}


@pytest.fixture
async def scratch(worker_index: int) -> AsyncIterator[Callable[..., str]]:
    """An empty database, and Alembic for it. Returns what Alembic printed."""
    name = f"relay_test_upgrade_{worker_index}"
    admin = await asyncpg.connect(f"postgresql://{PG}/relay_test")
    await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    await admin.execute(f'CREATE DATABASE "{name}"')

    def alembic(revision: str, command: str = "upgrade", *before: str, ok: bool = True) -> str:
        url = f"postgresql+asyncpg://{PG}/{name}"
        done = subprocess.run(
            [sys.executable, "-m", "alembic", *before, command, revision],
            cwd=ROOT,
            env={**os.environ, "RELAY_DATABASE_URL": url},
            capture_output=True,
            text=True,
        )
        assert (done.returncode == 0) == ok, done.stderr
        return done.stderr

    yield alembic
    await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    await admin.close()


async def test_capabilities_are_filled_in_for_existing_models(
    scratch: Callable[..., str], worker_index: int
):
    alembic = scratch
    alembic("0001")
    db = await asyncpg.connect(f"postgresql://{PG}/relay_test_upgrade_{worker_index}")
    team = uuid.uuid4()
    await db.execute("INSERT INTO teams (id, name, slug) VALUES ($1, 't', 't')", team)
    providers = {}
    for kind, upstream_id in CASES:
        if kind not in providers:
            providers[kind] = uuid.uuid4()
            await db.execute(
                "INSERT INTO providers (id, team_id, slug, name, kind) VALUES ($1, $2, $3, $3, $3)",
                providers[kind],
                team,
                kind,
            )
        await db.execute(
            "INSERT INTO models (id, team_id, provider_id, upstream_id, display_name, "
            "context_window, max_output_tokens) VALUES ($1, $2, $3, $4, $4, 1000, 100)",
            uuid.uuid4(),
            team,
            providers[kind],
            upstream_id,
        )
    alembic("head")
    rows = await db.fetch(
        "SELECT p.kind, m.upstream_id, m.kind AS model_kind, m.supports_tools, "
        "m.supports_tool_choice, m.supports_json_mode, m.supports_json_schema "
        "FROM models m JOIN providers p ON p.id = m.provider_id"
    )
    alembic("0001", "downgrade")
    columns = await db.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'models'"
    )
    assert not {"kind", "supports_tools"} & {r["column_name"] for r in columns}
    assert await db.fetchval("SELECT count(*) FROM models") == len(CASES)
    alembic("head")
    await db.close()
    assert {r["model_kind"] for r in rows} == {"chat"}
    assert {(r["kind"], r["upstream_id"]): tuple(r.values())[3:] for r in rows} == CASES


async def test_a_v0_2_0_provider_survives_the_way_up_and_down(
    scratch: Callable[..., str], worker_index: int
):
    alembic = scratch
    alembic("0002")
    db = await asyncpg.connect(f"postgresql://{PG}/relay_test_upgrade_{worker_index}")
    team, provider, model, off = (uuid.uuid4() for _ in range(4))
    await db.execute("INSERT INTO teams (id, name, slug) VALUES ($1, 't', 't')", team)
    await db.execute(
        "INSERT INTO providers (id, team_id, slug, name, kind, credential_ciphertext) "
        "VALUES ($1, $2, 'openai', 'OpenAI', 'openai', 'sealed')",
        provider,
        team,
    )
    for row, name, enabled in ((model, "in-use", True), (off, "switched-off", False)):
        await db.execute(
            "INSERT INTO models (id, team_id, provider_id, upstream_id, display_name, "
            "context_window, max_output_tokens, enabled) VALUES ($1, $2, $3, $4, $4, 1000, 100, $5)",
            row,
            team,
            provider,
            name,
            enabled,
        )
    await db.execute(
        "INSERT INTO model_pricing (id, model_id, version, input_micro_per_mtok, "
        "output_micro_per_mtok, created_at) VALUES ($1, $2, 1, 5, 6, now() - interval '9 days')",
        uuid.uuid4(),
        model,
    )
    kept = "SELECT id, slug, kind, credential_ciphertext FROM providers WHERE id = $1"
    before = await db.fetchrow(kept, provider)

    alembic("0003")
    assert await db.fetchrow(kept, provider) == before
    price = await db.fetchrow("SELECT * FROM model_pricing WHERE model_id = $1", model)
    assert (price["input_micro_per_mtok"], price["basis"]) == (5, "list")
    assert price["effective_from"] == price["created_at"]
    states = await db.fetch("SELECT upstream_id, disabled_by_admin, lifecycle FROM models")
    assert {tuple(r.values()) for r in states} == {
        ("in-use", False, "active"),
        ("switched-off", True, "active"),
    }

    # v0.2.0 cannot run a Gemini provider, so going back asks before it deletes one.
    await db.execute(
        "INSERT INTO providers (id, team_id, slug, name, kind, preset) "
        "VALUES ($1, $2, 'gemini', 'Gemini', 'gemini', 'gemini')",
        uuid.uuid4(),
        team,
    )
    assert "drop_new_providers" in alembic("0002", "downgrade", ok=False)
    assert await db.fetchval("SELECT count(*) FROM providers") == 2
    alembic("0002", "downgrade", "-x", "drop_new_providers=1")
    assert await db.fetchrow(kept, provider) == before
    assert await db.fetchval("SELECT count(*) FROM providers") == 1
    await db.close()


async def test_nothing_new_is_switched_on_for_a_v0_3_0_model(
    scratch: Callable[..., str], worker_index: int
):
    alembic = scratch
    alembic("0003")
    db = await asyncpg.connect(f"postgresql://{PG}/relay_test_upgrade_{worker_index}")
    team, provider, model = (uuid.uuid4() for _ in range(3))
    await db.execute("INSERT INTO teams (id, name, slug) VALUES ($1, 't', 't')", team)
    await db.execute(
        "INSERT INTO providers (id, team_id, slug, name, kind) VALUES ($1, $2, 'o', 'O', 'openai')",
        provider,
        team,
    )
    await db.execute(
        "INSERT INTO models (id, team_id, provider_id, upstream_id, display_name, "
        "context_window, max_output_tokens, supports_tools, enabled) "
        "VALUES ($1, $2, $3, 'gpt-6-luna', 'Luna', 1000, 100, true, true)",
        model,
        team,
        provider,
    )
    row = "SELECT * FROM models WHERE id = $1"
    before = dict(await db.fetchrow(row, model))
    alembic("0004")
    after = dict(await db.fetchrow(row, model))
    added = {k: after[k] for k in after.keys() - before.keys()}
    assert {k: after[k] for k in before} == before
    assert added == {
        "supports_vision": False, "supports_responses": False, "supports_responses_tools": False,
        "reasoning_efforts": "[]", "image_rule": None,
    }  # fmt: skip
    alembic("0003", "downgrade")
    assert dict(await db.fetchrow(row, model)) == before
    await db.close()
