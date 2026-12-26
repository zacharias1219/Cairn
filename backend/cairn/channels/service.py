"""Conversation lifecycle shared by every channel."""

from __future__ import annotations

import uuid

from cairn.channels.identity import resolve_customer
from cairn.channels.message import CustomerRef
from cairn.db.core import Jsonb, fetch_one, tenant_tx
from cairn.security.pii import redact_cards


async def start_conversation(
    tenant_id: uuid.UUID, channel: str, customer: CustomerRef | None = None, *, is_test: bool = False,
    subject: str | None = None, external_thread_id: str | None = None, verified: bool | None = None,
) -> tuple[uuid.UUID, uuid.UUID | None]:
    proven = bool(customer) and (customer.verified if verified is None else verified)
    async with tenant_tx(tenant_id) as conn:
        # A test conversation may look a customer up but never changes their record.
        cid = await resolve_customer(conn, tenant_id, customer, verified=proven and not is_test)
        state = {}
        if proven and customer.email:
            state = {"facts": {"verified": True, "email": customer.email.lower()}}
        row = await fetch_one(conn, """
            insert into conversations (tenant_id, customer_id, channel, is_test, subject, external_thread_id, state)
            values (%s,%s,%s,%s,%s,%s,%s) returning id""",
            (tenant_id, cid, channel, is_test, redact_cards(subject), external_thread_id, Jsonb(state)))
    return row["id"], cid
