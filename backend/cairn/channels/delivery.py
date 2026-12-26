"""How an agent reply leaves Cairn.

Web and playground replies go to the live connection as they are produced.
Every other channel registers a sender here; the orchestrator queues a
``deliver_reply`` job in the same transaction that stores the reply, so a
reply produced later (after a human approval, after a restart) reaches the
customer the same way as an immediate one, and a failed send is retried.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

from cairn.db.core import fetch_one, tenant_tx
from cairn.jobs.registry import job

# sender(tenant_id, conversation row, message row). Raise to have the job retried;
# a sender must be safe to run twice for the same message id.
Sender = Callable[[uuid.UUID, dict, dict], Awaitable[None]]
_SENDERS: dict[str, Sender] = {}

# Set by the process that holds the customers' live connections: conversation id -> event emitter.
LIVE: Callable[[str], Callable[[dict], Awaitable[None]]] | None = None


def live(conversation_id: uuid.UUID | str) -> Callable[[dict], Awaitable[None]] | None:
    """Where to push events for a conversation nobody is waiting on (a resumed turn, a person's reply)."""
    return LIVE(str(conversation_id)) if LIVE else None


def sender(channel: str):
    def register(fn: Sender) -> Sender:
        _SENDERS[channel] = fn
        return fn
    return register


def is_queued(channel: str) -> bool:
    return channel in _SENDERS


@job("deliver_reply")
async def deliver_reply(tenant_id: uuid.UUID, payload: dict) -> None:
    async with tenant_tx(tenant_id) as conn:
        msg = await fetch_one(conn, "select * from messages where id=%s", (payload["message_id"],))
        if msg is None:  # erased since
            return
        conv = await fetch_one(conn, "select * from conversations where id=%s", (msg["conversation_id"],))
    await _SENDERS[msg["channel"]](tenant_id, conv, msg)
