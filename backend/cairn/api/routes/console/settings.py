"""Tenant settings, users, roles and API keys (F16)."""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from cairn.api.deps import ALL_SCOPES, Principal, admin, audit, person_admin, viewer
from cairn.db.core import Jsonb, fetch_all, fetch_one, tenant_tx
from cairn.security.crypto import hash_password_async, random_token, sha256

router = APIRouter()

@router.get("/settings")
async def settings(p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        t = await fetch_one(conn, "select id, name, slug, plan, settings, widget_key, created_at from tenants "
                                  "where id=%s", (p.tenant_id,))
        users = await fetch_all(conn, "select id, email, name, role, created_at, last_login_at from users order by created_at")
        keys = await fetch_all(conn, "select id, name, prefix, scopes, created_at, last_used_at, revoked_at "
                                     "from api_keys order by created_at desc")
    return {"tenant": t, "users": users, "api_keys": keys}


class TenantSettings(BaseModel):
    retention_days: int | None = Field(default=None, ge=7, le=3650)
    monthly_cap_usd: float | None = None
    plan: str | None = Field(default=None, pattern="^(pilot|growth|scale)$")


@router.patch("/settings")
async def settings_patch(body: TenantSettings, p: Principal = Depends(admin)):
    changes = body.model_dump(exclude_none=True)
    async with tenant_tx(p.tenant_id) as conn:
        if "plan" in changes:
            await conn.execute("update tenants set plan=%s where id=%s", (changes.pop("plan"), p.tenant_id))
        if changes:
            await conn.execute("update tenants set settings = settings || %s where id=%s", (Jsonb(changes), p.tenant_id))
        await audit(conn, p, "settings.update", "tenant", body.model_dump(exclude_none=True))
    return {"ok": True}


@router.get("/settings/identity")
async def identity(p: Principal = Depends(person_admin)):
    """The secret a store's server signs customer identities with (README, "Add the chat")."""
    async with tenant_tx(p.tenant_id) as conn:
        t = await fetch_one(conn, "select identity_secret from tenants where id=%s", (p.tenant_id,))
        await audit(conn, p, "identity_secret.view", "tenant")
    return {"secret": t["identity_secret"]}


@router.post("/settings/identity/rotate")
async def identity_rotate(p: Principal = Depends(person_admin)):
    """Signatures made with the old secret stop working at once."""
    secret = random_token("id", 32)
    async with tenant_tx(p.tenant_id) as conn:
        await conn.execute("update tenants set identity_secret=%s where id=%s", (secret, p.tenant_id))
        await audit(conn, p, "identity_secret.rotate", "tenant")
    return {"secret": secret}


class UserBody(BaseModel):
    email: str
    name: str
    role: str = Field(pattern="^(admin|builder|viewer)$")
    password: str = Field(min_length=12, max_length=200)


@router.post("/users")
async def user_create(body: UserBody, p: Principal = Depends(person_admin)):
    password_hash = await hash_password_async(body.password)
    async with tenant_tx(p.tenant_id) as conn:
        row = await fetch_one(conn, "insert into users (tenant_id, email, name, password_hash, role) "
                                    "values (%s,lower(%s),%s,%s,%s) on conflict do nothing returning id",
                              (p.tenant_id, body.email, body.name, password_hash, body.role))
        if row is None:
            raise HTTPException(409, "that email address already has an account")
        await audit(conn, p, "user.create", f"user:{row['id']}", {"email": body.email, "role": body.role})
    return {"id": row["id"]}


class RoleBody(BaseModel):
    role: str = Field(pattern="^(admin|builder|viewer)$")


@router.patch("/users/{uid}")
async def user_role(uid: uuid.UUID, body: RoleBody, p: Principal = Depends(person_admin)):
    if uid == p.user_id:
        raise HTTPException(409, "you cannot change your own role")
    async with tenant_tx(p.tenant_id) as conn:
        before = await fetch_one(conn, "select role from users where id=%s for update", (uid,))
        if before is None:
            raise HTTPException(404, "not found")
        await conn.execute("update users set role=%s where id=%s", (body.role, uid))
        await audit(conn, p, "user.role_change", f"user:{uid}", {"from": before["role"], "to": body.role})
    return {"ok": True}


@router.delete("/users/{uid}")
async def user_remove(uid: uuid.UUID, p: Principal = Depends(person_admin)):
    if uid == p.user_id:
        raise HTTPException(409, "you cannot remove yourself")
    async with tenant_tx(p.tenant_id) as conn:
        gone = await fetch_one(conn, "delete from users where id=%s returning email, role", (uid,))
        if gone is None:
            raise HTTPException(404, "not found")
        await audit(conn, p, "user.remove", f"user:{uid}", gone)
    return {"ok": True}


class KeyBody(BaseModel):
    name: str
    scopes: list[Literal[ALL_SCOPES]] = Field(default=["read"], min_length=1)


@router.post("/api-keys")
async def key_create(body: KeyBody, p: Principal = Depends(person_admin)):
    scopes = sorted(set(body.scopes))
    token = random_token("ck")
    async with tenant_tx(p.tenant_id) as conn:
        row = await fetch_one(conn, "insert into api_keys (tenant_id, name, prefix, key_hash, scopes, created_by) "
                                    "values (%s,%s,%s,%s,%s,%s) returning id",
                              (p.tenant_id, body.name, token[:10], sha256(token), scopes, p.user_id))
        await audit(conn, p, "api_key.create", f"api_key:{row['id']}", {"name": body.name, "scopes": scopes})
    return {"id": row["id"], "key": token, "scopes": scopes}


@router.delete("/api-keys/{kid}")
async def key_revoke(kid: uuid.UUID, p: Principal = Depends(person_admin)):
    async with tenant_tx(p.tenant_id) as conn:
        await conn.execute("update api_keys set revoked_at=now() where id=%s", (kid,))
        await audit(conn, p, "api_key.revoke", f"api_key:{kid}")
    return {"ok": True}
