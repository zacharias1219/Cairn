"""Tenant settings, users, roles and API keys (F16)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from cairn.api.deps import Principal, admin, audit, viewer
from cairn.db.core import Jsonb, fetch_all, fetch_one, tenant_tx
from cairn.security.crypto import hash_password, random_token, sha256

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


class UserBody(BaseModel):
    email: str
    name: str
    role: str = Field(pattern="^(admin|builder|viewer)$")
    password: str = Field(min_length=8)


@router.post("/users")
async def user_create(body: UserBody, p: Principal = Depends(admin)):
    async with tenant_tx(p.tenant_id) as conn:
        row = await fetch_one(conn, "insert into users (tenant_id, email, name, password_hash, role) "
                                    "values (%s,lower(%s),%s,%s,%s) returning id",
                              (p.tenant_id, body.email, body.name, hash_password(body.password), body.role))
        await audit(conn, p, "user.create", f"user:{row['id']}", {"email": body.email, "role": body.role})
    return {"id": row["id"]}


class RoleBody(BaseModel):
    role: str = Field(pattern="^(admin|builder|viewer)$")


@router.patch("/users/{uid}")
async def user_role(uid: uuid.UUID, body: RoleBody, p: Principal = Depends(admin)):
    if uid == p.user_id:
        raise HTTPException(409, "you cannot change your own role")
    async with tenant_tx(p.tenant_id) as conn:
        before = await fetch_one(conn, "select role from users where id=%s", (uid,))
        await conn.execute("update users set role=%s where id=%s", (body.role, uid))
        await audit(conn, p, "user.role_change", f"user:{uid}", {"from": (before or {}).get("role"), "to": body.role})
    return {"ok": True}


class KeyBody(BaseModel):
    name: str
    scopes: list[str] = ["read"]


@router.post("/api-keys")
async def key_create(body: KeyBody, p: Principal = Depends(admin)):
    allowed = {"read", "write", "admin", "email:inbound", "chat"}
    scopes = sorted(set(body.scopes) & allowed) or ["read"]
    token = random_token("ck")
    async with tenant_tx(p.tenant_id) as conn:
        row = await fetch_one(conn, "insert into api_keys (tenant_id, name, prefix, key_hash, scopes, created_by) "
                                    "values (%s,%s,%s,%s,%s,%s) returning id",
                              (p.tenant_id, body.name, token[:10], sha256(token), scopes, p.user_id))
        await audit(conn, p, "api_key.create", f"api_key:{row['id']}", {"name": body.name, "scopes": scopes})
    return {"id": row["id"], "key": token, "scopes": scopes}


@router.delete("/api-keys/{kid}")
async def key_revoke(kid: uuid.UUID, p: Principal = Depends(admin)):
    async with tenant_tx(p.tenant_id) as conn:
        await conn.execute("update api_keys set revoked_at=now() where id=%s", (kid,))
        await audit(conn, p, "api_key.revoke", f"api_key:{kid}")
    return {"ok": True}
