"""Upgrading a database that already holds data."""

import os
import subprocess
import sys
import uuid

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


async def test_capabilities_are_filled_in_for_existing_models(worker_index: int):
    name = f"relay_test_upgrade_{worker_index}"
    admin = await asyncpg.connect(f"postgresql://{PG}/relay_test")
    await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    await admin.execute(f'CREATE DATABASE "{name}"')

    def alembic(revision: str, command: str = "upgrade") -> None:
        url = f"postgresql+asyncpg://{PG}/{name}"
        subprocess.run(
            [sys.executable, "-m", "alembic", command, revision],
            cwd=ROOT,
            env={**os.environ, "RELAY_DATABASE_URL": url},
            check=True,
            capture_output=True,
        )

    try:
        alembic("0001")
        db = await asyncpg.connect(f"postgresql://{PG}/{name}")
        team = uuid.uuid4()
        await db.execute("INSERT INTO teams (id, name, slug) VALUES ($1, 't', 't')", team)
        providers = {}
        for kind, upstream_id in CASES:
            if kind not in providers:
                providers[kind] = uuid.uuid4()
                await db.execute(
                    "INSERT INTO providers (id, team_id, slug, name, kind) "
                    "VALUES ($1, $2, $3, $3, $3)",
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
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close()
