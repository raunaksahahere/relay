import asyncio
import os

from alembic import context
from sqlalchemy import Connection, pool, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.models import Base

target_metadata = Base.metadata


def run(connection: Connection) -> None:
    # Several replicas may start together; only one may migrate at a time.
    connection.execute(text("SELECT pg_advisory_lock(727274)"))
    connection.commit()
    try:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
    finally:
        connection.execute(text("SELECT pg_advisory_unlock(727274)"))
        connection.commit()


async def main() -> None:
    engine = create_async_engine(os.environ["RELAY_DATABASE_URL"], poolclass=pool.NullPool)
    async with engine.connect() as connection:
        await connection.run_sync(run)
    await engine.dispose()


asyncio.run(main())
