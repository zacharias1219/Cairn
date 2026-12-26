"""Liveness says the process answers; readiness says it can do its job."""

import asyncio
import contextlib

from cairn.db import core

from .test_access import http


async def test_ready_when_the_database_is_up_and_migrated(database):
    async with http() as c:
        assert (await c.get("/healthz")).json()["ok"] is True
        r = await c.get("/readyz")
    assert r.status_code == 200 and r.json() == {"ready": True}


async def test_not_ready_while_a_migration_is_missing(database):
    async with core.system_tx() as conn:
        await conn.execute("delete from schema_migrations where name like '0002%'")
    try:
        async with http() as c:
            r = await c.get("/readyz")
            assert r.status_code == 503 and "migrat" in r.json()["problem"]
            assert (await c.get("/healthz")).status_code == 200
    finally:
        async with core.system_tx() as conn:
            await conn.execute("insert into schema_migrations (name) values ('0002_channels_and_policies.sql')")


async def test_not_ready_but_alive_when_the_database_is_gone(database, monkeypatch):
    @contextlib.asynccontextmanager
    async def unreachable():
        await asyncio.sleep(60)
        yield

    monkeypatch.setattr("cairn.db.migrate.system_tx", unreachable)
    async with http() as c:
        async with asyncio.timeout(5):
            r = await c.get("/readyz")
        assert r.status_code == 503 and "database" in r.json()["problem"]
        assert "postgres" not in r.text.lower()
        assert (await c.get("/healthz")).status_code == 200
