"""What people do with a conversation the AI handed over (F1).

While a conversation is 'escalated' it belongs to a person: customer
messages are kept for them and the AI does not answer. A person writes with
``human_reply`` and gives the conversation back with ``release``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from psycopg import AsyncConnection

from cairn.channels import delivery
from cairn.db.core import Jsonb, fetch_one, tenant_tx
from cairn.db.locks import exclusive
from cairn.jobs.queue import enqueue
from cairn.security.pii import redact_cards


class HandoffError(ValueError):
    pass


@asynccontextmanager
async def _open(tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> AsyncIterator[tuple[AsyncConnection, dict]]:
    # Same lock as a turn: an answer the AI is still writing goes out first and cannot undo this.
    async with exclusive(f"conversation:{conversation_id}"), tenant_tx(tenant_id) as conn:
        conv = await fetch_one(conn, "select * from conversations where id=%s for update", (conversation_id,))
        if conv is None:
            raise LookupError("conversation not found")
        if conv["ended_at"]:
            raise HandoffError("this conversation is closed")
        yield conn, conv


async def _audit(conn, tenant_id, actor_id, user: str, action: str, conversation_id, detail: dict) -> None:
    await conn.execute("""
        insert into admin_audit (tenant_id, actor_id, actor_label, action, target, detail) values (%s,%s,%s,%s,%s,%s)""",
        (tenant_id, actor_id, user, action, f"conversation:{conversation_id}", Jsonb(detail)))


async def release(tenant_id: uuid.UUID, conversation_id: uuid.UUID, user: str = "system", *,
                  actor_id: uuid.UUID | None = None) -> dict:
    """Give an escalated conversation back to the AI."""
    async with _open(tenant_id, conversation_id) as (conn, conv):
        if conv["status"] != "escalated":
            raise HandoffError("this conversation is not with the team")
        status = "awaiting_approval" if (conv["state"] or {}).get("pending_approval") else "active"
        # What the AI was waiting for before the handover has gone stale. A person looked at the
        # conversation, so its step and cost limits start again; otherwise it would come straight back.
        await conn.execute("update conversations set status=%s, state = state - 'hold_notice' - 'awaiting' "
                           "- 'pending_action' - 'conversation_steps' - 'cost_usd' where id=%s", (status, conversation_id))
        await _audit(conn, tenant_id, actor_id, user, "conversation.release", conversation_id, {})
    return {"conversation_id": str(conversation_id), "status": status}


async def human_reply(tenant_id: uuid.UUID, conversation_id: uuid.UUID, text: str, user: str, *,
                      actor_id: uuid.UUID | None = None) -> dict:
    """Send a person's reply through the customer's own channel. The conversation is theirs from here on."""
    text = redact_cards(text)
    async with _open(tenant_id, conversation_id) as (conn, conv):
        m = await fetch_one(conn, """
            insert into messages (tenant_id, conversation_id, customer_id, role, channel, content, metadata)
            values (%s,%s,%s,'human',%s,%s,%s) returning id, role, content, metadata, created_at""",
            (tenant_id, conversation_id, conv["customer_id"], conv["channel"], text, Jsonb({"author": user})))
        await conn.execute("update conversations set status='escalated', last_activity_at=now() where id=%s",
                           (conversation_id,))
        await _audit(conn, tenant_id, actor_id, user, "conversation.reply", conversation_id,
                     {"message_id": str(m["id"])})
        if not conv["is_test"] and delivery.is_queued(conv["channel"]):
            await enqueue(conn, tenant_id, "deliver_reply", {"message_id": str(m["id"])})
    if emit := delivery.live(conversation_id):
        await emit({"type": "reply", "text": text, "action": "human", "author": user, "citations": [],
                    "status": "escalated", "message_id": str(m["id"])})
    return m
