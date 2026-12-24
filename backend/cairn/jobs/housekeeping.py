"""Jobs that keep conversations, memory and handoffs moving."""

from __future__ import annotations

import logging
import uuid

import httpx

from cairn.db.core import fetch_all, fetch_one, tenant_tx
from cairn.jobs.registry import every, job
from cairn.memory.store import erase_customer, remember
from cairn.outcomes.engine import close_conversation, finalize_due

log = logging.getLogger("cairn.housekeeping")
IDLE_MINUTES = 30


@job("close_conversation")
async def close(tenant_id: uuid.UUID, p: dict) -> None:
    cid = uuid.UUID(p["conversation_id"])
    await close_conversation(tenant_id, cid, p.get("reason", "ended"))
    await remember(tenant_id, cid)


@job("erase_customer")
async def erase(tenant_id: uuid.UUID, p: dict) -> None:
    await erase_customer(tenant_id, uuid.UUID(p["customer_id"]), p.get("requested_by", "system"),
                         uuid.UUID(p["request_id"]) if p.get("request_id") else None)


@job("deliver_handoff")
async def deliver_handoff(tenant_id: uuid.UUID, p: dict) -> None:
    async with tenant_tx(tenant_id) as conn:
        h = await fetch_one(conn, "select * from handoffs where id=%s", (p["handoff_id"],))
    if not h:
        return
    status = "not configured"
    if p.get("webhook_url"):
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(p["webhook_url"], json={
                "reason": h["reason"], "reason_code": h["reason_code"],
                "conversation_id": str(h["conversation_id"]), "transcript": h["transcript"]})
            r.raise_for_status()
            status = "delivered"
    async with tenant_tx(tenant_id) as conn:
        await conn.execute("update handoffs set delivery_status=%s where id=%s", (status, h["id"]))


@every(60)
async def close_idle(tenant_id: uuid.UUID) -> None:
    async with tenant_tx(tenant_id) as conn:
        idle = await fetch_all(conn, """
            select id from conversations where ended_at is null and status in ('active','escalated')
              and last_activity_at < now() - make_interval(mins => %s)""", (IDLE_MINUTES,))
    for c in idle:
        await close(tenant_id, {"conversation_id": str(c["id"]), "reason": "inactivity"})


@every(60)
async def finalize_outcomes(tenant_id: uuid.UUID) -> None:
    await finalize_due(tenant_id)
