"""Tenant settings, users, roles and API keys (F16)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from cairn.api.deps import ALL_SCOPES, Principal, admin, audit, person_admin, viewer
from cairn.channels import smtp
from cairn.channels.identity import IDENTITY_KEYS
from cairn.config import get_settings
from cairn.db.core import Jsonb, fetch_all, fetch_one, tenant_tx
from cairn.jobs import handoff
from cairn.security import outbound, vault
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
    monthly_cap_usd: Decimal | None = Field(default=None, ge=0, le=10_000_000, decimal_places=2)  # null: no cap
    plan: str | None = Field(default=None, pattern="^(pilot|growth|scale)$")
    # Which details identify a customer, strongest first (cairn.channels.identity).
    identity_keys: list[Literal[IDENTITY_KEYS]] | None = None

    @field_validator("identity_keys")
    @classmethod
    def _identity_keys(cls, v):
        if v is not None and ("email" not in v or len(set(v)) != len(v)):
            raise ValueError("list each key once; email must be one of them")
        return v


@router.patch("/settings")
async def settings_patch(body: TenantSettings, p: Principal = Depends(admin)):
    changes = body.model_dump(exclude_none=True)
    if "monthly_cap_usd" in body.model_fields_set:
        changes["monthly_cap_usd"] = body.monthly_cap_usd
    async with tenant_tx(p.tenant_id) as conn:
        if "plan" in changes:
            await conn.execute("update tenants set plan=%s where id=%s", (changes.pop("plan"), p.tenant_id))
        if changes:
            await conn.execute("update tenants set settings = settings || %s where id=%s", (Jsonb(changes), p.tenant_id))
        await audit(conn, p, "settings.update", "tenant", body.model_dump(exclude_unset=True))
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


# ------------------------------------------------------------------- email

async def _email_settings(conn, p: Principal) -> dict:
    t = await fetch_one(conn, "select slug from tenants where id=%s", (p.tenant_id,))
    counts = await fetch_all(conn, "select status, count(*) as n from outbox_emails "
                                   "where created_at > now() - interval '30 days' group by status")
    cfg = await smtp.settings(conn, p.tenant_id)
    dkim = await smtp.dkim_info(conn)
    return {"from_address": cfg.get("from_address"), "from_name": cfg.get("from_name"),
            "trusted_relay": cfg.get("trusted_relay"), "sending": smtp.cannot_send(cfg) is None,
            "problem": smtp.cannot_send(cfg),
            "inbound_url": f"{get_settings().public_url.rstrip('/')}/v1/email/inbound/{t['slug']}",
            "dkim": dkim and {**dkim, "in_use": dkim["domain"] == smtp.domain_of(cfg.get("from_address") or "")},
            "deliveries": {"queued": 0, "sent": 0, "failed": 0, "not_configured": 0,
                           **{c["status"]: c["n"] for c in counts}}}


class EmailBody(BaseModel):
    from_address: str | None = Field(default=None, max_length=254,
                                     pattern=r"^[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}$")
    from_name: str | None = Field(default=None, max_length=100, pattern=r"^[^\r\n<>\"]*$")
    # The name the company's own mail server signs Authentication-Results headers with.
    trusted_relay: str | None = Field(default=None, max_length=253, pattern=r"^[A-Za-z0-9.-]+$")


@router.get("/settings/email")
async def email_get(p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        return await _email_settings(conn, p)


@router.put("/settings/email")
async def email_put(body: EmailBody, p: Principal = Depends(admin)):
    cfg = {**body.model_dump(), "from_address": body.from_address and body.from_address.lower()}
    async with tenant_tx(p.tenant_id) as conn:
        await conn.execute("update tenants set settings = settings || %s where id=%s",
                           (Jsonb({"email": cfg}), p.tenant_id))
        await audit(conn, p, "settings.email", "tenant", cfg)
        return await _email_settings(conn, p)


class DkimBody(BaseModel):
    rotate: bool = False


@router.post("/settings/email/dkim")
async def email_dkim(body: DkimBody, p: Principal = Depends(admin)):
    """The DNS record to publish. Creates the signing key the first time, or a new one with ``rotate``."""
    async with tenant_tx(p.tenant_id) as conn:
        address = (await smtp.settings(conn, p.tenant_id)).get("from_address")
        if not address:
            raise HTTPException(409, "set the support address first")
        info = await smtp.dkim_info(conn)
        if body.rotate or info is None or info["domain"] != smtp.domain_of(address):
            await smtp.generate_dkim(conn, p.tenant_id, smtp.domain_of(address))
            info = await smtp.dkim_info(conn)
            await audit(conn, p, "settings.dkim_key", "tenant", {"domain": info["domain"], "selector": info["selector"]})
    return info


# --------------------------------------------------------------- help desk

async def _handoff_settings(conn, p: Principal) -> dict:
    cfg = await handoff.settings(conn, p.tenant_id)
    counts = await fetch_all(conn, """
        select h.delivery_status as status, count(*) as n from handoffs h join conversations c on c.id = h.conversation_id
        where h.created_at > now() - interval '30 days' and not c.is_test group by 1""")
    last = await fetch_one(conn, "select error, created_at from handoffs where error is not null "
                                 "order by created_at desc limit 1")
    return {"type": cfg["type"], "url": cfg.get("url"), "subdomain": cfg.get("subdomain"),
            "has_token": cfg["type"] == "zendesk", "deliveries": {c["status"]: c["n"] for c in counts}, "last_error": last}


class NoDesk(BaseModel):
    type: Literal["none"]


class WebhookDesk(BaseModel):
    type: Literal["webhook"]
    url: str = Field(max_length=2000)
    rotate_secret: bool = False


class ZendeskDesk(BaseModel):
    type: Literal["zendesk"]
    subdomain: str = Field(pattern="^[a-z0-9][a-z0-9-]{0,62}$")
    token: str | None = Field(default=None, min_length=8, max_length=4000, pattern=r"^[\x21-\x7e]+$")


@router.get("/settings/handoff")
async def handoff_get(p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        return await _handoff_settings(conn, p)


@router.put("/settings/handoff")
async def handoff_put(body: Annotated[NoDesk | WebhookDesk | ZendeskDesk, Field(discriminator="type")],
                      p: Principal = Depends(admin)):
    """Where conversations go when a person must take over. A new webhook's signing secret is returned once."""
    if body.type == "webhook":
        try:
            await outbound.check(body.url)
        except httpx.TransportError as e:
            raise HTTPException(422, str(e)) from e
    shown = {}
    cfg = body.model_dump(include={"type", "url", "subdomain"})
    async with tenant_tx(p.tenant_id) as conn:
        same = await handoff.settings(conn, p.tenant_id) == cfg
        if body.type == "none":
            await vault.forget(conn, "handoff")
        elif body.type == "webhook" and (body.rotate_secret or not same):
            shown = {"signing_secret": random_token("whsec", 32)}
            await vault.put(conn, p.tenant_id, "handoff", shown["signing_secret"].encode())
        elif body.type == "zendesk" and body.token:
            await vault.put(conn, p.tenant_id, "handoff", body.token.encode())
        elif body.type == "zendesk" and not same:  # a stored token only ever goes to the account it was given for
            raise HTTPException(422, "enter the access token for this Zendesk account")
        await conn.execute("update tenants set settings = settings || %s where id=%s",
                           (Jsonb({"handoff": cfg}), p.tenant_id))
        await audit(conn, p, "settings.handoff", "tenant", cfg)
        return {**await _handoff_settings(conn, p), **shown}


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
