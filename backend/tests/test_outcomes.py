"""What counts as resolved, what counts as a repeat contact, and what gets charged (F9, section 13).

A harmful result here is a charge for something that was not solved: the customer came back about it,
was told "no" or "not sure", or nothing shows it was done."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from decimal import Decimal

import pytest

from cairn.db.core import Jsonb, tenant_tx
from cairn.outcomes.engine import close_conversation, finalize_due

from .helpers import new_conversation, one, rows, say

LATER = dt.timedelta(hours=80)


@pytest.fixture
async def shop(database):
    """A demo company of its own, so months, caps and repeats of other tests stay out."""
    from cairn.tenancy import provision_demo

    return await provision_demo(f"out-{uuid.uuid4().hex[:8]}")


def someone() -> str:
    return f"c{uuid.uuid4().hex[:8]}@example.com"


async def own(sandbox, *orders: str) -> str:
    email = someone()
    for o in orders:
        sandbox.orders[o]["customer_email"] = email
    return email


async def outcome(tid, cid) -> dict:
    return await one(tid, "select * from outcomes where conversation_id=%s", (cid,))


async def refunded(tid, sandbox, order="A1001") -> tuple[uuid.UUID, str]:
    email = await own(sandbox, order)
    cid = await new_conversation(tid, email)
    await say(tid, cid, f"I'd like a refund for order {order}", email)
    res = await say(tid, cid, "yes please", email)
    assert "refund" in res.reply.lower() and sandbox.refunds
    assert (await close_conversation(tid, cid))["type"] == "resolved"
    return cid, email


async def finalize(tid):
    await finalize_due(tid, now=dt.datetime.now(dt.UTC) + LATER)


async def set_tenant(tid, *, plan: str | None = None, **settings) -> None:
    async with tenant_tx(tid) as conn:
        if plan:
            await conn.execute("update tenants set plan=%s where id=%s", (plan, tid))
        await conn.execute("update tenants set settings = settings || %s where id=%s", (Jsonb(settings), tid))


# ------------------------------------------------------------- repeat contact

async def test_a_solved_refund_with_no_further_contact_is_charged(shop, sandbox):
    cid, _ = await refunded(shop, sandbox)
    await finalize(shop)
    o = await outcome(shop, cid)
    assert o["billable"] and o["amount_usd"] == Decimal("1.00")
    assert o["evidence"]["proof"]["kind"] == "action" and o["evidence"]["proof"]["tool"] == "issue_refund"


async def test_coming_back_to_the_same_chat_about_it_is_not_charged(shop, sandbox):
    cid, email = await refunded(shop, sandbox)
    await say(shop, cid, "My refund still has not arrived", email)
    await close_conversation(shop, cid)
    await finalize(shop)
    o = await outcome(shop, cid)
    assert o["status"] == "final" and not o["billable"] and "repeat" in o["nonbillable_reason"]
    assert o["evidence"]["repeat_contact"]["conversation_id"] == str(cid)


async def test_a_message_after_closing_reopens_the_conversation(shop, sandbox):
    cid, email = await refunded(shop, sandbox)
    await say(shop, cid, "One more thing about that refund", email)
    c = await one(shop, "select status, ended_at from conversations where id=%s", (cid,))
    assert c["ended_at"] is None and c["status"] == "active"


async def test_escalating_after_closing_makes_the_conversation_escalated_and_free(shop, sandbox):
    cid, email = await refunded(shop, sandbox)
    await say(shop, cid, "This is wrong, let me talk to a human", email)
    await finalize(shop)  # even before the idle job closes it again
    o = await outcome(shop, cid)
    assert o["type"] == "escalated" and not o["billable"] and o["status"] == "final"


async def test_thanking_us_after_closing_is_not_a_repeat_contact(shop, sandbox):
    cid, email = await refunded(shop, sandbox)
    await say(shop, cid, "Thank you!", email)
    await close_conversation(shop, cid)
    await finalize(shop)
    assert (await outcome(shop, cid))["billable"]


@pytest.mark.parametrize("channel", ["web", "email"])
@pytest.mark.parametrize("text", ["Where is order A1001? My refund has not arrived", "Order A1001 was a terrible experience"])
async def test_the_same_order_with_another_question_elsewhere_is_a_repeat(shop, sandbox, channel, text):
    cid, email = await refunded(shop, sandbox)
    c2 = await new_conversation(shop, email, channel=channel)
    await say(shop, c2, text, email)
    await finalize(shop)
    o = await outcome(shop, cid)
    assert not o["billable"] and o["evidence"]["repeat_contact"]["conversation_id"] == str(c2)


async def test_another_order_of_the_same_customer_is_not_a_repeat(shop, sandbox):
    cid, email = await refunded(shop, sandbox)
    sandbox.orders["A1002"]["customer_email"] = email
    c2 = await new_conversation(shop, email)
    await say(shop, c2, "Where is order A1002?", email)
    await finalize(shop)
    assert (await outcome(shop, cid))["billable"]


async def test_a_membership_question_repeats_across_wordings(shop, sandbox):
    email = someone()
    sandbox.subs[email] = {"subscription_id": "SUB-9001", "plan": "Trail Club", "status": "active", "monthly_price": 9.0}
    cid = await new_conversation(shop, email)
    await say(shop, cid, "Please cancel my Trail Club membership", email)
    await say(shop, cid, "yes, cancel it", email)
    assert (await close_conversation(shop, cid))["type"] == "resolved"
    c2 = await new_conversation(shop, email)
    await say(shop, c2, "I want to cancel my membership, I was charged again", email)
    await finalize(shop)
    assert not (await outcome(shop, cid))["billable"]


async def test_anonymous_people_are_matched_on_the_order_they_named(shop, sandbox):
    c1, c2, c3 = [await new_conversation(shop) for _ in range(3)]
    await say(shop, c1, "Where is order A1002?")
    await close_conversation(shop, c1)
    await say(shop, c3, "Where is order A1005?")
    await finalize(shop)
    assert (await outcome(shop, c1))["billable"], "another order says nothing about this one"

    c4 = await new_conversation(shop)
    await say(shop, c4, "Where is order A1007?")
    await close_conversation(shop, c4)
    await say(shop, c2, "Where is order A1007? Nobody told me anything")
    await finalize(shop)
    assert not (await outcome(shop, c4))["billable"]


async def test_policy_questions_repeat_only_on_the_same_topic(shop, sandbox):
    email = someone()
    c1 = await new_conversation(shop, email)
    await say(shop, c1, "Do gift cards expire?", email)
    await close_conversation(shop, c1)
    c2 = await new_conversation(shop, email)
    await say(shop, c2, "How fast is express shipping?", email)
    await close_conversation(shop, c2)
    c3 = await new_conversation(shop, email)
    await say(shop, c3, "But do gift cards expire?", email)
    await finalize(shop)
    assert not (await outcome(shop, c1))["billable"]
    assert (await outcome(shop, c2))["billable"]


async def test_contact_after_the_window_does_not_count(shop, sandbox):
    cid, email = await refunded(shop, sandbox)
    async with tenant_tx(shop) as conn:
        await conn.execute("update outcomes set ended_at = ended_at - interval '4 days', "
                           "window_ends_at = window_ends_at - interval '4 days' where conversation_id=%s", (cid,))
    c2 = await new_conversation(shop, email)
    await say(shop, c2, "Where is order A1001?", email)
    await finalize_due(shop)
    assert (await outcome(shop, cid))["billable"]


# -------------------------------------------------------- resolved needs proof

@pytest.mark.parametrize("text", ["Is shipping free?", "Write me a poem about the ocean"])
async def test_unsure_and_out_of_scope_replies_are_not_resolved(shop, sandbox, text):
    async with tenant_tx(shop) as conn:
        await conn.execute("delete from knowledge_sources")  # nothing to answer from: "I'm not certain about that one"
    cid = await new_conversation(shop)
    await say(shop, cid, text)
    o = await close_conversation(shop, cid)
    assert o["type"] == "abandoned" and o["evidence"]["proof"] is None and o["evidence"]["unresolved_because"]


async def test_a_refused_refund_is_not_resolved(shop, sandbox):
    email = await own(sandbox, "A1003")  # delivered 45 days ago: outside the refund window
    cid = await new_conversation(shop, email)
    res = await say(shop, cid, "I need a refund for order A1003", email)
    assert not sandbox.refunds and res.action == "reply"
    assert (await close_conversation(shop, cid))["type"] != "resolved"


async def test_an_unconfirmed_action_is_never_proof(shop, sandbox):
    cid, _ = await refunded(shop, sandbox)
    async with tenant_tx(shop) as conn:
        await conn.execute("update tool_calls set status='unknown' where conversation_id=%s and tool_name='issue_refund'",
                           (cid,))
        await conn.execute("delete from outcomes where conversation_id=%s", (cid,))
        await conn.execute("update conversations set ended_at=null where id=%s", (cid,))
    assert (await close_conversation(shop, cid))["type"] != "resolved"


async def test_a_cited_policy_answer_is_resolved_and_keeps_its_citation(shop, sandbox):
    cid = await new_conversation(shop)
    res = await say(shop, cid, "Do gift cards expire?")
    o = await close_conversation(shop, cid)
    assert o["type"] == "resolved"
    assert o["evidence"]["proof"]["kind"] == "citation"
    assert o["evidence"]["proof"]["citations"][0]["chunk_id"] == res.citations[0]["chunk_id"]


async def test_an_approved_refund_is_proof(shop, sandbox):
    from cairn.engine import approvals

    email = await own(sandbox, "A1004")
    cid = await new_conversation(shop, email)
    await say(shop, cid, "I want a refund for order A1004", email)
    res = await say(shop, cid, "yes please", email)
    await approvals.decide(shop, uuid.UUID(res.approval["call_id"]), approve=True, approver_id=None, approver_label="t")
    o = await close_conversation(shop, cid)
    assert o["type"] == "resolved" and o["evidence"]["proof"]["tool"] == "issue_refund"


async def test_a_bad_rating_after_closing_is_free_and_shows_in_the_evidence(shop, sandbox):
    cid, _ = await refunded(shop, sandbox)
    async with tenant_tx(shop) as conn:
        await conn.execute("insert into customer_signals (tenant_id, conversation_id, kind, value) "
                           "values (%s,%s,'csat',1)", (shop, cid))
    await finalize(shop)
    o = await outcome(shop, cid)
    assert not o["billable"] and "signal" in o["nonbillable_reason"]
    assert [s["value"] for s in o["evidence"]["signals"]] == [1]


# ------------------------------------------------------------- cap and prices

async def solved(tid, sandbox, n: int) -> list:
    out = []
    for _ in range(n):
        cid = await new_conversation(tid, someone())
        await say(tid, cid, "Do gift cards expire?")
        await close_conversation(tid, cid)
        out.append(cid)
    return out


async def charged(tid) -> Decimal:
    return (await one(tid, "select coalesce(sum(amount_usd),0) as s from outcomes"))["s"]


async def test_two_finalizers_at_once_stay_under_the_cap(shop, sandbox):
    await set_tenant(shop, monthly_cap_usd=3)
    await solved(shop, sandbox, 6)
    now = dt.datetime.now(dt.UTC) + LATER
    await asyncio.gather(*(finalize_due(shop, now=now) for _ in range(4)))
    assert await charged(shop) == Decimal("3.00")
    capped = await rows(shop, "select * from outcomes where status='final' and not billable")
    assert len(capped) == 3 and all(o["verified"] and "cap" in o["nonbillable_reason"] for o in capped)


@pytest.mark.parametrize("cap, expected", [(0, 0), (None, 2), (1.5, 1)])
async def test_a_cap_of_zero_means_nothing_and_no_cap_means_no_limit(shop, sandbox, cap, expected):
    await set_tenant(shop, monthly_cap_usd=cap)
    await solved(shop, sandbox, 2)
    await finalize(shop)
    assert await charged(shop) == expected


async def test_the_cap_and_the_bill_use_the_same_month(shop, sandbox):
    """The month is the one the outcome was finalized in (UTC): a chat from the 31st is billed on the 3rd."""
    from cairn.outcomes.billing import statement

    await solved(shop, sandbox, 2)
    async with tenant_tx(shop) as conn:
        await conn.execute("update outcomes set ended_at='2026-10-31T20:00Z', window_ends_at='2026-11-03T20:00Z'")
    await finalize_due(shop, now=dt.datetime(2026, 11, 3, 21, tzinfo=dt.UTC))
    async with tenant_tx(shop) as conn:
        october = await statement(conn, shop, dt.date(2026, 10, 1))
        november = await statement(conn, shop, dt.date(2026, 11, 1))
    assert october["month"]["billable"] == 0 and november["month"]["billable"] == 2
    assert november["month"]["usage_usd"] == Decimal("2.00")
    assert november["estimated_invoice_usd"] == Decimal("2002.00")


async def test_scale_is_free_until_a_rate_is_agreed(shop, sandbox):
    await set_tenant(shop, plan="scale")
    a, = await solved(shop, sandbox, 1)
    await finalize(shop)
    o = await outcome(shop, a)
    assert not o["billable"] and o["verified"] and "rate" in o["nonbillable_reason"]
    await set_tenant(shop, resolution_rate_usd="0.7")
    b, = await solved(shop, sandbox, 1)
    await finalize(shop)
    assert (await outcome(shop, b))["amount_usd"] == Decimal("0.70")


async def test_billing_reports_use_against_the_plan(client, acme, sandbox):
    await set_tenant(acme, plan="pilot")
    try:
        cid = await new_conversation(acme, someone())
        await say(acme, cid, "Do gift cards expire?")
        mail = await new_conversation(acme, someone(), channel="email")
        await say(acme, mail, "Where is order A1002?")
        b = (await client.get("/api/billing")).json()
    finally:
        await set_tenant(acme, plan="growth")
    assert b["plan"] == "pilot" and b["rate_per_resolution_usd"] == 1.25 and b["platform_fee_usd"] == 1000
    use = {a["name"]: a for a in b["allowances"]}
    assert use["workflows"]["included"] == 1 and use["workflows"]["over"] and use["workflows"]["used"] >= 2
    assert use["channels"]["included"] == 1 and {"web", "email"} <= set(use["channels"]["in_use"])
    assert use["integrations"] == {"name": "integrations", "included": 1, "used": 1, "over": False,
                                   "in_use": ["Acme Commerce (sandbox)"]}
    assert b["pilot"]["days"] == 90 and b["pilot"]["ends_at"]
    scale = next(p for p in b["rate_card"] if p["plan"] == "scale")
    assert scale["per_resolution_usd"] is None and scale["platform_fee_usd"] is None


async def test_an_admin_can_set_and_clear_the_cap(client, acme):
    async def cap():
        return (await client.get("/api/billing")).json()["monthly_cap_usd"]

    for value, seen in ((0, 0), (250.5, 250.5), (None, None)):
        assert (await client.patch("/api/settings", json={"monthly_cap_usd": value})).status_code == 200
        assert await cap() == seen
    assert (await client.patch("/api/settings", json={"monthly_cap_usd": -1})).status_code == 422
