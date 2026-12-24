"""Test chat against the draft configuration (F11)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from cairn.api.deps import Principal, viewer
from cairn.api.routes.console.conversations import trail_for
from cairn.channels.message import ChannelInfo, CustomerRef, Message
from cairn.channels.service import start_conversation
from cairn.db.core import fetch_one, tenant_tx
from cairn.engine.orchestrator import handle_message

router = APIRouter()

class PlaygroundStart(BaseModel):
    email: str | None = None
    verified: bool = True


@router.post("/playground/sessions")
async def playground_start(body: PlaygroundStart, p: Principal = Depends(viewer)):
    ref = CustomerRef(email=body.email, verified=body.verified) if body.email else None
    cid, _ = await start_conversation(p.tenant_id, "playground", ref, is_test=True)
    return {"conversation_id": cid}


class PlaygroundMessage(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    use_draft: bool = True
    simulate_failure: str | None = Field(default=None, max_length=2000,
                                         description="Replace the first draft with this text to watch the supervisor")


@router.post("/playground/sessions/{cid}/messages")
async def playground_message(cid: uuid.UUID, body: PlaygroundMessage, p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        c = await fetch_one(conn, "select is_test, channel, state from conversations where id=%s", (cid,))
    if c is None or not c["is_test"]:
        raise HTTPException(404, "playground session not found")
    facts = (c["state"] or {}).get("facts", {})
    msg = Message(tenant_id=str(p.tenant_id), channel=ChannelInfo(type="playground"),
                  customer=CustomerRef(email=facts.get("email"), verified=bool(facts.get("verified"))),
                  content=body.content)
    events: list[dict] = []

    async def emit(e: dict) -> None:
        events.append(e)

    inject = {"drafts": [body.simulate_failure]} if body.simulate_failure else None
    res = await handle_message(msg, cid, emit=emit, use_draft_config=body.use_draft, inject=inject)
    async with tenant_tx(p.tenant_id) as conn:
        t = await fetch_one(conn, "select * from turns where id=%s", (res.turn_id,))
        t["trail"] = (await trail_for(conn, [res.turn_id]))[res.turn_id]
    return {"result": res.__dict__, "turn": t, "events": events}
