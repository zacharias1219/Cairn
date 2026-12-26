"""Jobs that keep conversations and memory moving."""

from __future__ import annotations

import logging
import uuid

from cairn.db.core import fetch_all, tenant_tx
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
