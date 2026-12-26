"""Sign-in, sign-out and the current principal."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from cairn.api.deps import SESSION_COOKIE, Principal, audit, signed_in, viewer
from cairn.config import get_settings
from cairn.db.core import anon_tx, fetch_one, tenant_tx
from cairn.security import ratelimit
from cairn.security.crypto import check_password, hash_password_async, issue_session

router = APIRouter()


def _start_session(response: Response, user: dict) -> None:
    s = get_settings()
    response.set_cookie(SESSION_COOKIE, issue_session(user["id"], user["tenant_id"], user["session_epoch"]),
                        httponly=True, samesite="lax", secure=s.secure_cookies,
                        max_age=s.session_ttl_hours * 3600, path="/")


class Login(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=200)


@router.post("/auth/login")
async def login(body: Login, request: Request, response: Response):
    # Taken before the check, so guesses sent in parallel cannot all slip through.
    limits = ((ratelimit.LOGIN_ACCOUNT, body.email.strip().lower()), (ratelimit.LOGIN_IP, ratelimit.client_ip(request)))
    for limit, key in limits:
        ratelimit.enforce(limit, key)
    async with anon_tx() as conn:
        u = await fetch_one(conn, "select * from auth_user_by_email(%s)", (body.email,))
    if not await check_password(body.password, u["password_hash"] if u else None):
        raise HTTPException(401, "Email or password is incorrect")
    for limit, key in limits:
        ratelimit.give_back(limit, key)
    _start_session(response, u)
    async with tenant_tx(u["tenant_id"]) as conn:
        await conn.execute("update users set last_login_at=now() where id=%s", (u["id"],))
    return {"ok": True, "role": u["role"]}


@router.post("/auth/logout")
async def logout(response: Response):
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


class PasswordChange(BaseModel):
    current: str
    new: str = Field(min_length=12, max_length=200)


@router.post("/auth/password")
async def change_password(body: PasswordChange, response: Response, p: Principal = Depends(signed_in)):
    """Change your own password. Every other session ends; this one continues."""
    async with tenant_tx(p.tenant_id) as conn:
        u = await fetch_one(conn, "select password_hash from users where id=%s", (p.user_id,))
    ratelimit.enforce(ratelimit.LOGIN_ACCOUNT, p.label)
    if not await check_password(body.current, u["password_hash"]):
        raise HTTPException(403, "The current password is incorrect")
    ratelimit.give_back(ratelimit.LOGIN_ACCOUNT, p.label)
    new_hash = await hash_password_async(body.new)
    async with tenant_tx(p.tenant_id) as conn:
        u = await fetch_one(conn, "update users set password_hash=%s, session_epoch=session_epoch+1 where id=%s "
                                  "returning id, tenant_id, session_epoch", (new_hash, p.user_id))
        await audit(conn, p, "user.password_change", f"user:{p.user_id}")
    _start_session(response, u)
    return {"ok": True}


@router.get("/auth/me")
async def me(p: Principal = Depends(viewer)):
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
