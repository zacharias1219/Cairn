"""What is kept, and for how long (F7, F10).

Harmful results: order records lying around after a chat has ended, conversations kept past the period the company
promised its customers, and invoices that can no longer be explained because their outcomes went too."""

from __future__ import annotations

import datetime as dt
import uuid

import psycopg
import pytest

from cairn.db.core import Jsonb, fetch_all, system_tx, tenant_tx
from cairn.engine import approvals
from cairn.jobs import housekeeping, worker
from cairn.jobs.queue import enqueue
from cairn.outcomes.engine import close_conversation, finalize_due

from .helpers import new_conversation, one, rows, say


@pytest.fixture
async def shop(database):
    from cairn.tenancy import provision_demo

    return await provision_demo(f"ret-{uuid.uuid4().hex[:8]}")


async def customer_with_order(shop, sandbox, order="A1005") -> str:
    email = f"r{uuid.uuid4().hex[:8]}@example.com"
    sandbox.orders[order].update(customer_email=email, shipping_address="77 Larkspur Lane, Boulder, CO 80302")
    return email


async def close_through_the_queue(tid, cid) -> None:
    async with tenant_tx(tid) as conn:
        await enqueue(conn, tid, "close_conversation", {"conversation_id": str(cid)})
    await worker.run_pending()


LIVE = ("Larkspur", "Summit 20", '"total"', "monthly_price")


async def live_data(tid, cid) -> list[str]:
    found = []
    for table, col, key in (("conversations", "state", "id"), ("checkpoints", "state", "conversation_id"),
                            ("outcomes", "evidence", "conversation_id")):
        for r in await rows(tid, f"select {col}::text as v from {table} where {key}=%s", (cid,)):
            found += [f"{table}.{col}: {x}" for x in LIVE if x in r["v"]]
    return found


# ------------------------------------------------------------ live account data

async def test_order_records_are_dropped_when_the_conversation_closes(shop, sandbox):
    email = await customer_with_order(shop, sandbox)
    cid = await new_conversation(shop, email)
    await say(shop, cid, "Where is order A1005?", email)
    assert await live_data(shop, cid), "needed while they are talking"
    await close_through_the_queue(shop, cid)
    assert await live_data(shop, cid) == []
    memory = await rows(shop, "select content from memory_items where source_conversation_id=%s", (cid,))
    assert any("A1005" in m["content"] for m in memory), "the conversation was summed up first"


async def test_a_customer_who_returns_gets_a_fresh_look_up(shop, sandbox):
    email = await customer_with_order(shop, sandbox)
    cid = await new_conversation(shop, email)
    await say(shop, cid, "Can you refund order A1005? It has not shipped", email)
    await close_through_the_queue(shop, cid)
    sandbox.orders["A1005"].update(status="shipped", carrier="UPS", tracking="1Z9", eta="Friday")
    res = await say(shop, cid, "Where is it? Status please", email)
    assert "UPS" in res.reply
    await close_through_the_queue(shop, cid)
    assert await live_data(shop, cid) == []


async def test_what_an_approval_still_needs_is_kept_until_it_is_decided(shop, sandbox):
    email = await customer_with_order(shop, sandbox, "A1004")
    cid = await new_conversation(shop, email)
    await say(shop, cid, "I want a refund for order A1004", email)
    res = await say(shop, cid, "yes please", email)
    await close_through_the_queue(shop, cid)
    done = await approvals.decide(shop, uuid.UUID(res.approval["call_id"]), approve=True, approver_id=None,
                                  approver_label="t")
    assert "refund of $249.00" in done.reply
    async with tenant_tx(shop) as conn:
        await conn.execute("update conversations set ended_at = now() - interval '1 hour' where id=%s", (cid,))
    await housekeeping.forget_account_data(shop)
    assert await live_data(shop, cid) == []


async def test_a_conversation_closed_from_the_console_is_covered_too(shop, sandbox):
    email = await customer_with_order(shop, sandbox)
    cid = await new_conversation(shop, email)
    await say(shop, cid, "Where is order A1005?", email)
    await close_conversation(shop, cid)
    await housekeeping.forget_account_data(shop)
    assert await live_data(shop, cid), "a moment for the summary to be written"
    async with tenant_tx(shop) as conn:
        await conn.execute("update conversations set ended_at = now() - interval '1 hour' where id=%s", (cid,))
    await housekeeping.forget_account_data(shop)
    assert await live_data(shop, cid) == []


# ------------------------------------------------------------------ retention

async def age(tid, cid, days: int) -> None:
    async with tenant_tx(tid) as conn:
        await conn.execute("update conversations set last_activity_at = now() - make_interval(days => %s) where id=%s",
                           (days, cid))


async def keep(tid, days: int) -> None:
    async with tenant_tx(tid) as conn:
        await conn.execute("update tenants set settings = settings || %s where id=%s", (Jsonb({"retention_days": days}), tid))


async def test_old_conversations_go_and_their_outcomes_stay_countable(shop, sandbox):
    email = await customer_with_order(shop, sandbox)
    old, recent = [await new_conversation(shop, email) for _ in range(2)]
    for cid in (old, recent):
        await say(shop, cid, "Where is order A1005?", email)
        await close_through_the_queue(shop, cid)
    async with tenant_tx(shop) as conn:
        await conn.execute("update memory_items set created_at = now() - interval '40 days' where source_conversation_id=%s",
                           (old,))
    await finalize_due(shop, now=dt.datetime.now(dt.UTC) + dt.timedelta(hours=80))
    before = await one(shop, "select * from outcomes where conversation_id=%s", (recent,))
    await age(shop, old, 40)
    await keep(shop, 30)
    await housekeeping.apply_retention(shop)

    async with system_tx() as conn:
        tables = await fetch_all(conn, "select table_name as t from information_schema.columns where table_schema='public' "
                                       "and column_name='conversation_id' and table_name <> 'outcomes'")
        assert {"checkpoints", "turn_traces", "messages", "tool_calls", "supervisor_verdicts"} <= {r["t"] for r in tables}
        for r in tables:
            left = await fetch_all(conn, f"select 1 from {r['t']} where conversation_id=%s", (old,))
            assert not left, f"{r['t']} kept rows of an expired conversation"
    assert await rows(shop, "select 1 from turn_traces where conversation_id=%s", (recent,))
    assert not await rows(shop, "select 1 from memory_items where created_at < now() - interval '30 days'")
    o = await one(shop, "select * from outcomes where conversation_id=%s", (old,))
    assert o["type"] == "resolved" and o["status"] == "final" and "tool_results" not in o["evidence"]
    assert await one(shop, "select * from outcomes where conversation_id=%s", (recent,)) == before
    assert await one(shop, "select 1 from customers where email=%s", (email,)), "still an active customer"


async def test_a_customer_not_seen_since_goes_as_well(shop, sandbox):
    email = await customer_with_order(shop, sandbox)
    cid = await new_conversation(shop, email)
    await say(shop, cid, "thanks", email)
    await close_conversation(shop, cid)
    await finalize_due(shop, now=dt.datetime.now(dt.UTC) + dt.timedelta(hours=80))
    await age(shop, cid, 40)
    async with tenant_tx(shop) as conn:
        await conn.execute("update customers set last_seen_at = now() - interval '40 days'")
    await keep(shop, 30)
    await housekeeping.apply_retention(shop)
    assert not await rows(shop, "select 1 from customers")


async def test_an_outcome_still_being_judged_keeps_its_conversation(shop, sandbox):
    cid = await new_conversation(shop)
    await say(shop, cid, "Do gift cards expire?")
    await close_conversation(shop, cid)
    await age(shop, cid, 40)
    await keep(shop, 30)
    await housekeeping.apply_retention(shop)
    assert await one(shop, "select 1 from conversations where id=%s", (cid,))


async def test_retention_may_delete_from_the_trail_and_still_not_change_it(shop, sandbox):
    cid = await new_conversation(shop)
    await say(shop, cid, "Do gift cards expire?")
    for flag, statement in (("off", "delete from turn_traces"), ("on", "update turn_traces set summary='edited'")):
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            async with tenant_tx(shop) as conn:
                await conn.execute("select set_config('cairn.retention', %s, true)", (flag,))
                await conn.execute(statement)
