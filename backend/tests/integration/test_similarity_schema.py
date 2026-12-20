"""Schema tests for incident embeddings and incident full-text search."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.integration

AUTH = "/api/v1/auth"
ORGS = "/api/v1/organizations"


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


async def test_incident_search_tsv_is_generated(
    client: AsyncClient, db_engine: AsyncEngine
) -> None:
    reg = await client.post(
        AUTH + "/register", json={"email": "tsv@example.com", "password": "password99"}
    )
    hdrs = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    org = await client.post(ORGS, json={"name": "Org", "slug": "tsv-org"}, headers=hdrs)
    org_id = org.json()["id"]
    created = await client.post(
        f"{ORGS}/{org_id}/incidents",
        json={"title": "Checkout 502 errors", "severity": "sev2"},
        headers=hdrs,
    )
    assert created.status_code == 201, created.text
    incident_id = created.json()["id"]

    async with db_engine.connect() as conn:
        res = await conn.execute(
            text(
                "SELECT search_tsv @@ to_tsquery('simple', '502') " "FROM incidents WHERE id = :id"
            ),
            {"id": incident_id},
        )
        assert res.scalar() is True
