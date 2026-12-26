"""Authentication, roles and the admin audit log for the console API."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request
from psycopg import AsyncConnection

from cairn.db.core import Jsonb, anon_tx, fetch_one, tenant_tx
from cairn.security.crypto import read_session, sha256

ROLE_RANK = {"none": -1, "viewer": 0, "builder": 1, "admin": 2}
SESSION_COOKIE = "cairn_session"


@dataclass
class Principal:
    tenant_id: uuid.UUID
    user_id: uuid.UUID | None
    role: str
    label: str
    kind: str  # "user" | "api_key"
    scopes: tuple[str, ...] = ()


# What a narrow key may read: the scope is "<area>:read", the area is the first path segment
# after /api. Paths that are not listed need a broad scope (read, write or admin).
READ_AREAS = {
    "conversations": "conversations", "turns": "conversations",
    "audit": "audit", "audit-log": "audit",
    "customers": "customers", "erasures": "customers",
    "outcomes": "outcomes", "billing": "outcomes",
    "overview": "insights", "insights": "insights",
    "knowledge": "knowledge",
}
BROAD_SCOPES = {"read": "viewer", "write": "builder", "admin": "admin"}
CHANNEL_SCOPES = ("email:inbound", "chat")  # used by the public channel routes, never here
ALL_SCOPES = (*BROAD_SCOPES, *CHANNEL_SCOPES, *sorted({f"{a}:read" for a in READ_AREAS.values()}))


async def current_principal(request: Request) -> Principal:
    token = request.cookies.get(SESSION_COOKIE)
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    if not token:
        raise HTTPException(401, "not signed in")
    if token.startswith("ck_"):
        return await _api_key(token)
    claims = read_session(token)
    if not claims:
        raise HTTPException(401, "session expired")
    # The role is read on every request, so a demotion or removal is immediate.
    async with tenant_tx(claims["tid"]) as conn:
        u = await fetch_one(conn, "select id, tenant_id, email, role, session_epoch from users where id=%s",
                            (claims["sub"],))
    if u is None or u["session_epoch"] != claims.get("epoch"):
        raise HTTPException(401, "session expired")
    return Principal(u["tenant_id"], u["id"], u["role"], u["email"], "user")


async def _api_key(token: str) -> Principal:
    async with anon_tx() as conn:
        row = await fetch_one(conn, "select * from auth_api_key(%s)", (sha256(token),))
    if row is None:
        raise HTTPException(401, "invalid API key")
    scopes = tuple(row["scopes"])
    roles = [BROAD_SCOPES[s] for s in scopes if s in BROAD_SCOPES]
    return Principal(row["tenant_id"], None, max(roles, key=ROLE_RANK.__getitem__, default="none"),
                     f"api-key:{token[:10]}", "api_key", scopes)


def _narrow_read(request: Request, p: Principal) -> bool:
    area = READ_AREAS.get(request.url.path.removeprefix("/api/").split("/")[0])
    return request.method == "GET" and area is not None and f"{area}:read" in p.scopes


def role(minimum: str, *, person: bool = False):
    """Require a role; with ``person``, a signed-in human and not an API key."""
    async def dep(request: Request, p: Principal = Depends(current_principal)) -> Principal:
        if person and p.kind != "user":
            raise HTTPException(403, "this needs a signed-in person, not an API key")
        if ROLE_RANK[p.role] < ROLE_RANK[minimum] and not (minimum == "viewer" and _narrow_read(request, p)):
            raise HTTPException(403, f"requires the {minimum} role" if p.kind == "user"
                                else "this API key's scopes do not cover this request")
        return p
    return dep


viewer, builder, admin = role("viewer"), role("builder"), role("admin")
person_builder, person_admin = role("builder", person=True), role("admin", person=True)
signed_in = role("viewer", person=True)


async def audit(conn: AsyncConnection, p: Principal, action: str, target: str | None = None,
                detail: dict | None = None) -> None:
    await conn.execute("""
        insert into admin_audit (tenant_id, actor_id, actor_label, action, target, detail)
        values (%s,%s,%s,%s,%s,%s)""", (p.tenant_id, p.user_id, p.label, action, target, Jsonb(detail or {})))
