"""Public channel endpoints: the web chat widget, inbound email, and the sandbox MCP server."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from cairn.api.demo_page import CSP as DEMO_CSP
from cairn.api.demo_page import render
from cairn.api.deps import Principal, builder
from cairn.api.realtime import hub
from cairn.channels import email as email_channel
from cairn.channels import smtp
from cairn.channels.message import ChannelInfo, CustomerRef, Message
from cairn.channels.service import start_conversation
from cairn.db.core import Jsonb, anon_tx, fetch_all, fetch_one, tenant_tx
from cairn.engine.config import load_config
from cairn.engine.orchestrator import handle_message
from cairn.jobs.queue import enqueue
from cairn.security import ratelimit
from cairn.security.crypto import check_identity, random_token, sha256
from cairn.tools.sandbox_commerce import SANDBOX

log = logging.getLogger("cairn.public")
router = APIRouter()
AUTH_TIMEOUT = 10  # seconds a new socket has to say who it is
WIDGET_DIST = Path(os.environ.get("CAIRN_WIDGET_DIST") or Path(__file__).resolve().parents[4] / "widget" / "dist")


async def _tenant_by_key(key: str) -> dict:
    async with anon_tx() as conn:
        t = await fetch_one(conn, "select * from auth_tenant_by_widget_key(%s)", (key,))
    if t is None:
        raise HTTPException(401, "unknown widget key")
    return t


class IdentifyBody(BaseModel):
    # No ":" anywhere: it separates the parts of the signed text, and moving it would move the claim.
    email: str | None = Field(default=None, max_length=320, pattern="^[^:]*$")
    name: str | None = Field(default=None, max_length=200)
    customer_id: str | None = Field(default=None, max_length=200, pattern="^[^:]*$")
    phone: str | None = Field(default=None, max_length=50, pattern="^[^:]*$")
    issued_at: int | None = None
    signature: str | None = Field(default=None, max_length=200)


class SessionBody(BaseModel):
    key: str
    session_token: str | None = None
    customer: IdentifyBody | None = None


async def _session(tenant_id, token: str) -> dict | None:
    async with tenant_tx(tenant_id) as conn:
        return await fetch_one(conn, "select * from chat_sessions where token_hash=%s and expires_at > now()",
                               (sha256(token),))


async def _verified_email(tid, s: dict) -> str | None:
    """The signed identity this session was opened with, if any."""
    if not s["customer_id"] or not (s["data"] or {}).get("verified"):
        return None
    async with tenant_tx(tid) as conn:
        return (await fetch_one(conn, "select email from customers where id=%s", (s["customer_id"],)))["email"]


async def _resume(tid, token: str, ref: CustomerRef | None) -> dict | None:
    """Continue a stored session, but only for the identity it was opened with.

    Browsers are shared: when someone else (or nobody) is signed in now, the
    stored session ends and the caller starts a new one.
    """
    s = await _session(tid, token)
    if s is None:
        return None
    if await _verified_email(tid, s) != (ref.email if ref else None):
        async with tenant_tx(tid) as conn:
            await conn.execute("update chat_sessions set expires_at=now() where id=%s", (s["id"],))
        return None
    async with tenant_tx(tid) as conn:
        conv = await fetch_one(conn, "select status, ended_at from conversations where id=%s", (s["conversation_id"],))
        if conv["ended_at"] is not None:
            return None
        msgs = await fetch_all(conn, "select id, role, content, metadata, created_at from messages "
                                     "where conversation_id=%s order by created_at", (s["conversation_id"],))
    return {"conversation_id": s["conversation_id"], "messages": msgs, "resumed": True, "status": conv["status"]}


@router.post("/v1/chat/sessions")
async def chat_session(body: SessionBody, request: Request):
    ratelimit.enforce(ratelimit.CHAT_SESSION_IP, ratelimit.client_ip(request))
    t = await _tenant_by_key(body.key)
    tid = t["id"]
    identity, ref = "none", None
    if body.customer and body.customer.email:
        c = body.customer
        identity = check_identity(t["identity_secret"], c.email, c.issued_at, c.signature,
                                  customer_id=c.customer_id, phone=c.phone)
        # Only a verified identity links the chat to a customer record and its memory.
        if identity == "verified":
            ref = CustomerRef(email=c.email.lower(), name=c.name, crm_id=c.customer_id, phone=c.phone, verified=True)
    verified = ref is not None
    if body.session_token and (resumed := await _resume(tid, body.session_token, ref)):
        return {**resumed, "session_token": body.session_token, "verified": verified, "identity": identity}
    cid, cust = await start_conversation(tid, "web", ref)
    token = random_token("cs", 24)
    async with tenant_tx(tid) as conn:
        await conn.execute("""
            insert into chat_sessions (tenant_id, conversation_id, customer_id, token_hash, data, expires_at)
            values (%s,%s,%s,%s,%s,%s)""",
            (tid, cid, cust, sha256(token), Jsonb({"verified": verified,
                                                   "name": body.customer.name if body.customer else None}),
             dt.datetime.now(dt.UTC) + dt.timedelta(days=7)))
    return {"session_token": token, "conversation_id": cid, "messages": [], "resumed": False, "status": "active",
            "verified": verified, "identity": identity}


@router.get("/v1/widget/config")
async def widget_config(key: str):
    t = await _tenant_by_key(key)
    async with tenant_tx(t["id"]) as conn:
        cfg, _ = await load_config(conn)
        tenant = await fetch_one(conn, "select name, settings from tenants where id=%s", (t["id"],))
    brand = cfg.get("brand", {})
    return {"name": brand.get("name", tenant["name"]), "agent_name": brand.get("agent_name", "Assistant"),
            "accent": (tenant["settings"] or {}).get("accent", "#2f5d50"),
            "greeting": brand.get("greeting", f"Hi! I'm the {brand.get('name', tenant['name'])} assistant. "
                                              "Ask me about orders, refunds, shipping or your membership."),
            "suggestions": brand.get("suggestions", ["Where is my order?", "Start a return", "Is shipping free?"])}


async def _run_turn(tid, conv_id, content: str, verified_email: str | None):
    msg = Message(tenant_id=str(tid), channel=ChannelInfo(type="web"),
                  customer=CustomerRef(email=verified_email, verified=bool(verified_email)), content=content)
    return await handle_message(msg, conv_id, emit=hub.emitter(str(conv_id)))


async def _read(ws: WebSocket) -> dict:
    """The next frame; anything that is not a JSON object reads as an empty one."""
    try:
        data = json.loads(await ws.receive_text())
    except (ValueError, KeyError):
        return {}
    return data if isinstance(data, dict) else {}


async def _authenticate(ws: WebSocket) -> tuple[uuid.UUID, dict] | None:
    """The first frame carries the credentials: in the URL they would end up in access logs."""
    try:
        hello = await asyncio.wait_for(_read(ws), AUTH_TIMEOUT)
        t = await _tenant_by_key(str(hello.get("key", "")))
    except (TimeoutError, HTTPException):
        return None
    s = await _session(t["id"], str(hello.get("token", "")))
    return (t["id"], s) if s and hello.get("type") == "auth" else None


async def _request_close(tid, conv_id: str) -> None:
    """Queue the close once, however often the customer asks."""
    async with tenant_tx(tid) as conn:
        c = await fetch_one(conn, "select ended_at from conversations where id=%s for update", (conv_id,))
        queued = await fetch_one(conn, "select 1 from jobs where kind='close_conversation' and status in "
                                       "('queued','running') and payload->>'conversation_id'=%s limit 1", (conv_id,))
        if c and c["ended_at"] is None and not queued:
            await enqueue(conn, tid, "close_conversation", {"conversation_id": conv_id, "reason": "ended by customer"})


@router.websocket("/v1/chat/ws")
async def chat_ws(ws: WebSocket):
    await ws.accept()
    try:
        auth = await _authenticate(ws)
    except WebSocketDisconnect:
        return
    if auth is None:
        await ws.close(code=4401)
        return
    tid, s = auth
    conv_id = str(s["conversation_id"])
    email = await _verified_email(tid, s)
    hub.add(conv_id, ws, str(s["customer_id"]) if s["customer_id"] else None)
    running: asyncio.Task | None = None

    async def turn(content: str) -> None:
        try:
            await _run_turn(tid, uuid.UUID(conv_id), content, email)
        except Exception:  # noqa: BLE001 - the customer sees a calm error, the log keeps the detail
            log.exception("turn failed")
            await hub.send(conv_id, {"type": "error", "message": "Something went wrong on our side. Please try again."})

    try:
        await ws.send_json({"type": "ready", "conversation_id": conv_id})
        while True:
            data = await _read(ws)
            kind = data.get("type")
            if kind == "message":
                content = str(data.get("content", "")).strip()[:4000]
                if not content:
                    continue
                if running and not running.done():
                    await ws.send_json({"type": "error", "message": "Still working on your last message"})
                    continue
                if ratelimit.take(ratelimit.CHAT_MESSAGE, conv_id):
                    await ws.send_json({"type": "error", "message": "That's a lot of messages at once. "
                                                                    "Please wait a moment and try again."})
                    continue
                running = asyncio.create_task(turn(content))
            elif kind == "feedback":
                value = data.get("value")
                if isinstance(value, int) and 1 <= value <= 5 and not ratelimit.take(ratelimit.CHAT_FEEDBACK, conv_id):
                    async with tenant_tx(tid) as conn:
                        await conn.execute("""
                            insert into customer_signals (tenant_id, conversation_id, customer_id, kind, value, comment)
                            values (%s,%s,(select customer_id from conversations where id=%s),%s,%s,%s)""",
                            (tid, conv_id, conv_id, "csat", value, str(data.get("comment") or "")[:1000] or None))
                    await ws.send_json({"type": "feedback.ok"})
            elif kind == "end":
                await _request_close(tid, conv_id)
                await ws.send_json({"type": "ended"})
            elif kind == "ping":
                await ws.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    finally:
        hub.remove(conv_id, ws)


class ChatHttp(BaseModel):
    key: str
    token: str
    content: str = Field(min_length=1, max_length=4000)


@router.post("/v1/chat/messages")
async def chat_http(body: ChatHttp):
    """HTTP fallback for environments without WebSockets."""
    t = await _tenant_by_key(body.key)
    s = await _session(t["id"], body.token)
    if s is None:
        raise HTTPException(401, "session expired")
    ratelimit.enforce(ratelimit.CHAT_MESSAGE, str(s["conversation_id"]))
    res = await _run_turn(t["id"], s["conversation_id"], body.content, None)
    return {"reply": res.reply, "action": res.action, "citations": res.citations, "status": res.status}


# -------------------------------------------------------------- email

@router.post("/v1/email/inbound/{slug}")
async def email_inbound(slug: str, request: Request):
    key = request.headers.get("x-cairn-key", "")
    async with anon_tx() as conn:
        k = await fetch_one(conn, "select * from auth_api_key(%s)", (sha256(key),)) if key else None
        tenant = await fetch_one(conn, "select * from auth_tenant_by_slug(%s)", (slug,))
    if tenant is None or k is None or k["tenant_id"] != tenant["id"] or "email:inbound" not in k["scopes"]:
        raise HTTPException(401, "an API key with the email:inbound scope is required")
    tid = tenant["id"]
    ratelimit.enforce(ratelimit.INBOUND, str(tid))
    raw = await request.body()
    if len(raw) > email_channel.MAX_RAW_BYTES:
        raise HTTPException(413, "email is too large")
    async with tenant_tx(tid) as conn:
        cfg = await smtp.settings(conn, tid)
    msg = await asyncio.to_thread(email_channel.parse_inbound, raw, str(tid), trusted_relay=cfg.get("trusted_relay"))
    env = msg.channel.envelope
    if env["automatic"] or env["from"] == cfg.get("from_address"):
        return {"ignored": "automatic message"}
    if not env["from"]:
        raise HTTPException(422, "the email has no usable From address")
    if not msg.content:
        raise HTTPException(422, "empty message after removing quoted text")
    ratelimit.enforce(ratelimit.INBOUND_SENDER, f"{tid}:{env['from']}")
    seen = await email_channel.claim(tid, env["message_key"])
    if seen and seen["processed_at"]:
        return {"conversation_id": seen["conversation_id"], "duplicate": True}
    if seen:
        raise HTTPException(503, "this email is being handled now", headers={"Retry-After": "300"})
    try:
        conv_id = await email_channel.find_thread(tid, env)
        if conv_id is None:
            # Mail the relay calls forged is answered like anyone's, but never filed under the customer it names.
            who = None if env["sender_auth"] == "fail" else msg.customer
            conv_id, _ = await start_conversation(tid, "email", who, subject=env["subject"],
                                                  external_thread_id=env["thread_root"], verified=False)
        res = await handle_message(msg, conv_id)  # the reply is queued for delivery with the turn
    except Exception:
        await email_channel.release(tid, env["message_key"])
        raise
    await email_channel.settle(tid, env["message_key"], conv_id)
    return {"conversation_id": conv_id, "reply": res.reply, "action": res.action}


# ------------------------------------------------------- sandbox + demo

@router.post("/sandbox/mcp/commerce")
async def sandbox_mcp(request: Request, p: Principal = Depends(builder)):
    """The mock commerce server, for demo companies; an API key with the write scope works as its credential."""
    async with tenant_tx(p.tenant_id) as conn:
        if not (await fetch_one(conn, "select is_demo from tenants where id=%s", (p.tenant_id,)))["is_demo"]:
            raise HTTPException(404, "not found")
    return SANDBOX.handle(await request.json())


@router.get("/widget.js")
async def widget_js():
    f = WIDGET_DIST / "cairn-widget.js"
    if not f.exists():
        raise HTTPException(404, "widget not built: run `npm run build` in widget/")
    return FileResponse(f, media_type="application/javascript", headers={"cache-control": "public, max-age=300"})


@router.get("/demo/{slug}", response_class=HTMLResponse)
async def demo_store(slug: str, request: Request, signed_in_as: str | None = Query(default=None, alias="as")):
    async with anon_tx() as conn:
        t = await fetch_one(conn, "select * from auth_tenant_by_slug(%s)", (slug,))
    if t is None or not t["is_demo"]:
        raise HTTPException(404, "not found")
    async with tenant_tx(t["id"]) as conn:
        row = await fetch_one(conn, "select widget_key, identity_secret from tenants where id=%s", (t["id"],))
    base = str(request.base_url).rstrip("/")
    # The demo signs its sample customers server-side, exactly as a real store would.
    return HTMLResponse(render(t["name"], row["widget_key"], base, row["identity_secret"], signed_in_as),
                        headers={"content-security-policy": DEMO_CSP, "cache-control": "no-store"})
