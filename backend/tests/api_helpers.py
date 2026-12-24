"""Helpers for integration tests that drive the HTTP API."""

from __future__ import annotations

from uuid import UUID, uuid4

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

AUTH = "/api/v1/auth"
ORGS = "/api/v1/organizations"
Hdrs = dict[str, str]
Factory = async_sessionmaker[AsyncSession]


async def register_org(client: AsyncClient) -> tuple[UUID, Hdrs]:
    """Register a fresh user and create an org they own."""
    email = f"{uuid4().hex[:10]}@example.com"
    reg = await client.post(AUTH + "/register", json={"email": email, "password": "password99"})
    hdrs = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    org = await client.post(
        ORGS, json={"name": "Org", "slug": f"org-{uuid4().hex[:10]}"}, headers=hdrs
    )
    return UUID(org.json()["id"]), hdrs


async def create_incident(
    client: AsyncClient,
    org_id: UUID,
    hdrs: Hdrs,
    title: str,
    description: str | None = None,
) -> UUID:
    body: dict[str, str] = {"title": title, "severity": "sev2"}
    if description is not None:
        body["description"] = description
    resp = await client.post(f"{ORGS}/{org_id}/incidents", json=body, headers=hdrs)
    assert resp.status_code == 201, resp.text
    return UUID(resp.json()["id"])


def similar_url(org_id: UUID, incident_id: UUID) -> str:
    return f"{ORGS}/{org_id}/incidents/{incident_id}/similar"
