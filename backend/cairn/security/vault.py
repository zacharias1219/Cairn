"""Sealed per-tenant credentials, by name (the ``tenant_secrets`` table)."""

from __future__ import annotations

import uuid

from psycopg import AsyncConnection

from cairn.db.core import Jsonb, fetch_one
from cairn.security.crypto import seal, unseal


async def put(conn: AsyncConnection, tenant_id: uuid.UUID, name: str, value: bytes, meta: dict | None = None) -> None:
    ciphertext, wrapped = seal(value, tenant_id)
    await conn.execute("""
        insert into tenant_secrets (tenant_id, name, ciphertext, wrapped_key, meta) values (%s,%s,%s,%s,%s)
        on conflict (tenant_id, name) do update set ciphertext=excluded.ciphertext, wrapped_key=excluded.wrapped_key,
          meta=excluded.meta, created_at=now()""", (tenant_id, name, ciphertext, wrapped, Jsonb(meta or {})))


async def get(conn: AsyncConnection, tenant_id: uuid.UUID, name: str) -> bytes | None:
    row = await fetch_one(conn, "select ciphertext, wrapped_key from tenant_secrets where name=%s", (name,))
    return unseal(bytes(row["ciphertext"]), bytes(row["wrapped_key"]), tenant_id) if row else None


async def meta(conn: AsyncConnection, name: str) -> dict | None:
    """What may be shown about a stored credential; None when there is none."""
    row = await fetch_one(conn, "select meta, created_at from tenant_secrets where name=%s", (name,))
    return {**row["meta"], "created_at": row["created_at"]} if row else None


async def forget(conn: AsyncConnection, name: str) -> None:
    await conn.execute("delete from tenant_secrets where name=%s", (name,))
