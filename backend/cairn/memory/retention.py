"""What is dropped when a conversation closes, and what goes when the company's retention period is over."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from psycopg import AsyncConnection

from cairn.db.core import fetch_all, fetch_one, tenant_tx
from cairn.memory.store import STRIP_OUTCOME

SUMMARY_GRACE = dt.timedelta(minutes=10)  # the memory job reads the order it sums up
BATCH = 200
DONE_JOBS_DAYS = 30

# Closed for good unless the customer returns, and then the records are looked up again.
_CLOSED = """ended_at is not null and account_data_removed_at is null
  and jsonb_typeof(coalesce(state->'pending_approval', 'null')) = 'null'
  and not exists (select 1 from turns t where t.conversation_id = conversations.id and t.status='running')"""


async def forget_account_data(tenant_id: uuid.UUID, conversation_id: uuid.UUID | None = None) -> int:
    """Remove order and membership records from closed conversations (F7: live data is not kept).

    One conversation right away, or every one that has been closed for a while."""
    async with tenant_tx(tenant_id) as conn:
        ids = [r["id"] for r in await fetch_all(conn, f"""
            select id from conversations where {_CLOSED} and (id = %(id)s or (%(id)s::uuid is null and ended_at < %(before)s))
            limit {BATCH} for update skip locked""",
            {"id": conversation_id, "before": dt.datetime.now(dt.UTC) - SUMMARY_GRACE})]
        await conn.execute("update conversations set state = state - 'tok' #- '{facts,order}' #- '{facts,subscription}', "
                           "account_data_removed_at=now() where id = any(%s)", (ids,))
        # Checkpoints exist to continue a turn, and no turn is left to continue. The trail stays.
        await conn.execute("delete from checkpoints where conversation_id = any(%s)", (ids,))
    return len(ids)


async def apply_retention(tenant_id: uuid.UUID) -> int:
    """Delete conversations, memories and customers older than ``settings.retention_days``."""
    async with tenant_tx(tenant_id) as conn:
        t = await fetch_one(conn, "select settings->>'retention_days' as days from tenants where id=%s", (tenant_id,))
        await conn.execute("delete from jobs where status='done' and run_at < now() - make_interval(days => %s)",
                           (DONE_JOBS_DAYS,))
    if not t["days"]:
        return 0
    cutoff, total = dt.datetime.now(dt.UTC) - dt.timedelta(days=int(t["days"])), 0
    while n := await _conversations(tenant_id, cutoff):
        total += n
    async with _retention(tenant_id) as conn:
        for statement in (
            "delete from memory_items where created_at < %s",
            # What outside agents did without a conversation, and signals and calls left without one.
            "delete from pap_actions where created_at < %s",
            "delete from pap_sessions where expires_at < %s",
            "delete from tool_calls where conversation_id is null and created_at < %s",
            "delete from rule_decisions where conversation_id is null and created_at < %s",
            "delete from customer_signals where conversation_id is null and created_at < %s",
            "delete from customers c where last_seen_at < %s and not exists (select 1 from conversations v where "
            "v.customer_id = c.id) and not exists (select 1 from erasure_requests e where e.customer_id = c.id "
            "and e.status <> 'completed')",
        ):
            await conn.execute(statement, (cutoff,))
    return total


@asynccontextmanager
async def _retention(tenant_id: uuid.UUID) -> AsyncIterator[AsyncConnection]:
    async with tenant_tx(tenant_id) as conn:
        await conn.execute("select set_config('cairn.retention', 'on', true)")
        yield conn


async def _conversations(tenant_id: uuid.UUID, cutoff: dt.datetime) -> int:
    async with _retention(tenant_id) as conn:
        ids = [r["id"] for r in await fetch_all(conn, f"""
            select id from conversations c where last_activity_at < %s and not exists (
              select 1 from outcomes o where o.conversation_id = c.id and o.status='pending')
            limit {BATCH} for update skip locked""", (cutoff,))]
        await conn.execute(f"update outcomes set customer_id=null, {STRIP_OUTCOME} where conversation_id = any(%s)", (ids,))
        await conn.execute("delete from conversations where id = any(%s)", (ids,))  # everything else hangs off it
    return len(ids)
