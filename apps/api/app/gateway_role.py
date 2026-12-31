"""Creates or updates the PostgreSQL role the Rust gateway connects as.

Run after `alembic upgrade head`: `python -m app.gateway_role`. It can be repeated. The role
reads configuration and writes accounting. It cannot read users, sessions, invitations or
audit logs, and cannot change configuration, issue keys or edit the ledger.
"""

import asyncio
import os

import asyncpg

ROLE = "relay_gateway"

GRANTS = {
    "teams": "SELECT",
    "providers": "SELECT",
    "models": "SELECT",
    "model_pricing": "SELECT",
    "routing_policies": "SELECT",
    "routing_rules": "SELECT",
    "rate_limit_policies": "SELECT",
    "guardrails": "SELECT",
    "semantic_caches": "SELECT",
    "prompts": "SELECT (id, team_id, name, archived_at)",
    "prompt_versions": "SELECT (prompt_id, version, content)",
    "prompt_labels": "SELECT",
    # SELECT ... FOR UPDATE needs UPDATE on some column. created_at has no effect on behaviour.
    "budgets": "SELECT, UPDATE (created_at)",
    "api_keys": "SELECT, UPDATE (last_used_at)",
    "budget_periods": "SELECT, INSERT, UPDATE (spent_micro, reserved_micro)",
    "budget_reservations": "SELECT, INSERT, UPDATE (status, settled_at)",
    "usage_ledger": "SELECT, INSERT",
    "gateway_requests": "SELECT, INSERT, UPDATE",
    "provider_attempts": "INSERT",
    "circuit_breaker_events": "INSERT",
}


async def grant(url: str, password: str) -> None:
    db = await asyncpg.connect(url.replace("postgresql+asyncpg://", "postgresql://", 1))
    try:
        async with db.transaction():
            await db.execute("SELECT pg_advisory_xact_lock(728_001)")
            database = await db.fetchval("SELECT quote_ident(current_database())")
            quoted = await db.fetchval("SELECT quote_literal($1::text)", password)
            if not await db.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", ROLE):
                await db.execute(f"CREATE ROLE {ROLE}")
            await db.execute(
                f"ALTER ROLE {ROLE} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {quoted}"
            )
            await db.execute(f"GRANT CONNECT ON DATABASE {database} TO {ROLE}")
            await db.execute(f"GRANT USAGE ON SCHEMA public TO {ROLE}")
            # Start from nothing, so a privilege removed above is also removed here.
            await db.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {ROLE}")
            for table, privileges in GRANTS.items():
                await db.execute(f"GRANT {privileges} ON {table} TO {ROLE}")
    finally:
        await db.close()


def main() -> None:
    password = os.environ.get("RELAY_GATEWAY_DB_PASSWORD", "")
    if len(password) < 16:
        raise SystemExit("RELAY_GATEWAY_DB_PASSWORD needs at least 16 characters")
    asyncio.run(grant(os.environ["RELAY_DATABASE_URL"], password))
    print(f"Role {ROLE} is ready")


if __name__ == "__main__":
    main()
