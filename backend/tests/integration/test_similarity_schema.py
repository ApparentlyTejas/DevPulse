"""Schema tests for incident embeddings and the incident version column."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool
from testcontainers.postgres import PostgresContainer

from alembic import command
from alembic.config import Config

pytestmark = pytest.mark.integration

PREVIOUS_REVISION = "c3d4e5f6a7b8"


async def test_vector_extension_and_embeddings_table_exist(db_engine: AsyncEngine) -> None:
    async with db_engine.connect() as conn:
        ext = await conn.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'vector'"))
        assert ext.scalar() == 1
        col = await conn.execute(
            text(
                "SELECT udt_name FROM information_schema.columns "
                "WHERE table_name = 'incident_embeddings' AND column_name = 'embedding'"
            )
        )
        assert col.scalar() == "vector"


async def test_incidents_have_version_but_no_full_text_column(db_engine: AsyncEngine) -> None:
    async with db_engine.connect() as conn:
        cols = await conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'incidents'"
            )
        )
        names = {row[0] for row in cols}
        indexes = await conn.execute(
            text("SELECT indexname FROM pg_indexes WHERE tablename = 'incidents'")
        )
        index_names = {row[0] for row in indexes}
    assert "version" in names
    assert "search_tsv" not in names
    assert "ix_incidents_search_tsv" not in index_names


async def test_migration_round_trips(pg_container: PostgresContainer) -> None:
    """upgrade head, downgrade one revision, upgrade head again, on a scratch database."""
    host = pg_container.get_container_host_ip()
    port = pg_container.get_exposed_port(5432)
    user, password = pg_container.username, pg_container.password
    scratch = f"roundtrip_{uuid4().hex[:8]}"
    base = f"postgresql+asyncpg://{user}:{password}@{host}:{port}"

    admin = create_async_engine(f"{base}/{pg_container.dbname}", isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{scratch}"'))
    await admin.dispose()

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"{base}/{scratch}")

    def run(action: str, revision: str) -> None:
        getattr(command, action)(cfg, revision)

    probe = create_async_engine(f"{base}/{scratch}", poolclass=NullPool)

    async def tables() -> set[str]:
        async with probe.connect() as conn:
            rows = await conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            )
            return {r[0] for r in rows}

    async def incident_columns() -> set[str]:
        async with probe.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns WHERE table_name = 'incidents'"
                )
            )
            return {r[0] for r in rows}

    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, run, "upgrade", "head")
        assert "incident_embeddings" in await tables()
        assert "version" in await incident_columns()

        await loop.run_in_executor(None, run, "downgrade", PREVIOUS_REVISION)
        assert "incident_embeddings" not in await tables()
        assert "version" not in await incident_columns()

        await loop.run_in_executor(None, run, "upgrade", "head")
        assert "incident_embeddings" in await tables()
        assert "version" in await incident_columns()
    finally:
        await probe.dispose()
