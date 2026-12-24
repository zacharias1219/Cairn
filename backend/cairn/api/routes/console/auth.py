"""Sign-in, sign-out and the current principal."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from cairn.api.deps import SESSION_COOKIE, Principal, current_principal
from cairn.config import get_settings
from cairn.db.core import anon_tx, fetch_one, tenant_tx
from cairn.security.crypto import issue_session, verify_password

router = APIRouter()

class Login(BaseModel):
    email: str
    password: str


@router.post("/auth/login")
async def login(body: Login, response: Response):
    async with anon_tx() as conn:
        u = await fetch_one(conn, "select * from auth_user_by_email(%s)", (body.email,))
    if u is None or not verify_password(body.password, u["password_hash"]):
        raise HTTPException(401, "Email or password is incorrect")
    token = issue_session(u["id"], u["tenant_id"], u["role"], body.email.lower())
    s = get_settings()
    response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax", secure=s.cookie_secure,
                        max_age=s.session_ttl_hours * 3600, path="/")
    async with tenant_tx(u["tenant_id"]) as conn:
        await conn.execute("update users set last_login_at=now() where id=%s", (u["id"],))
    return {"ok": True, "role": u["role"]}


@router.post("/auth/logout")
async def logout(response: Response):
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/auth/me")
async def me(p: Principal = Depends(current_principal)):
    async with tenant_tx(p.tenant_id) as conn:
        t = await fetch_one(conn, "select id, name, slug, plan, widget_key, settings from tenants where id=%s",
                            (p.tenant_id,))
        u = await fetch_one(conn, "select id, email, name, role from users where id=%s", (p.user_id,)) if p.user_id else None
        pending = await fetch_one(conn, """select count(*) as n from tool_calls tc
            left join conversations c on c.id = tc.conversation_id
            where tc.status='pending_approval' and not coalesce(c.is_test, false)""")
        esc = await fetch_one(conn, "select count(*) as n from conversations where status='escalated' and not is_test")
    return {"tenant": t, "user": u or {"name": p.label, "role": p.role}, "role": p.role,
            "counts": {"approvals": pending["n"], "escalations": esc["n"]},
            "model_mode": "claude" if get_settings().use_claude else "sandbox"}
