"""Jobs that keep conversations and memory moving."""

from __future__ import annotations

import logging
import uuid

from cairn.db.core import fetch_all, tenant_tx
from cairn.jobs.registry import every, job
from cairn.memory import erasure_log, retention
from cairn.memory.store import erase_customer, remember
from cairn.outcomes.engine import close_conversation, finalize_due

log = logging.getLogger("cairn.housekeeping")
IDLE_MINUTES = 30


@job("close_conversation")
async def close(tenant_id: uuid.UUID, p: dict) -> None:
    cid = uuid.UUID(p["conversation_id"])
    await close_conversation(tenant_id, cid, p.get("reason", "ended"))
    await remember(tenant_id, cid)
    await retention.forget_account_data(tenant_id, cid)


@job("remember")
async def remember_conversation(tenant_id: uuid.UUID, p: dict) -> None:
    await remember(tenant_id, uuid.UUID(p["conversation_id"]))


@job("erase_customer")
async def erase(tenant_id: uuid.UUID, p: dict) -> None:
    await erase_customer(tenant_id, None, "", request_id=uuid.UUID(p["request_id"]))


@every(60)
async def log_erasures(tenant_id: uuid.UUID) -> None:
    await erasure_log.record(tenant_id)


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


@every(300)
async def forget_account_data(tenant_id: uuid.UUID) -> None:
    await retention.forget_account_data(tenant_id)


@every(3600)
async def apply_retention(tenant_id: uuid.UUID) -> None:
    await retention.apply_retention(tenant_id)
