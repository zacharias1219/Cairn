"""An approval does exactly what the reviewer was shown, or says why it did not."""

from __future__ import annotations

import asyncio

from cairn.channels.message import CustomerRef
from cairn.channels.service import start_conversation
from cairn.db.core import tenant_tx
from cairn.engine import approvals, recovery
from cairn.rules.engine import load_active_rules
from cairn.tools import layer

from .helpers import new_conversation, one, rows, say

SAM = "sam.patel@example.com"


async def _direct(tid, email=SAM, scope="direct"):
    """What an outside agent's action leaves behind: a parked call with a customer and no conversation."""
    _, customer = await start_conversation(tid, "pap", CustomerRef(email=email, verified=True))
    async with tenant_tx(tid) as conn:
        rules, tools = await load_active_rules(conn), await layer.load_tools(conn)
    return await layer.request_tool(
        None, tid, tools["issue_refund"], {"order_id": "A1004", "amount": 249, "reason": "broken pole"}, rules=rules,
        ids={"customer_id": customer}, scope=scope, source="pap",
        rule_context={"customer": {"verified": True, "email": email}, "conversation": {"outside_agent": True}})


async def _parked(tid):
    cid = await new_conversation(tid, SAM)
    await say(tid, cid, "I want a refund for order A1004", SAM)
    return cid, (await say(tid, cid, "yes", SAM)).approval["call_id"]


async def _decide(tid, call_id, approve=True):
    return await approvals.decide(tid, call_id, approve=approve, approver_id=None, approver_label="Riley")


async def _set_tool(tid, name, enabled):
    async with tenant_tx(tid) as conn:
        await conn.execute("update tools set enabled=%s where name=%s", (enabled, name))


async def test_approving_an_outside_agents_action_runs_it(client, acme, sandbox):
    call = await _direct(acme)
    assert call.status == "pending_approval"
    r = await client.post(f"/api/approvals/{call.call_id}", json={"approve": True})
    assert r.status_code == 200 and r.json()["status"] == "succeeded", r.text
    assert [x["amount"] for x in sandbox.refunds] == [249]
    row = await one(acme, "select status, approver_label from tool_calls where id=%s", (call.call_id,))
    assert row["status"] == "succeeded" and row["approver_label"] == "admin@acme.test"


async def test_denying_an_outside_agents_action_runs_nothing(acme, sandbox):
    call = await _direct(acme, scope="direct-deny")
    res = await _decide(acme, call.call_id, approve=False)
    assert res.status == "denied" and not sandbox.refunds


async def test_the_rules_are_checked_again_when_a_person_approves(acme, sandbox):
    cid, call_id = await _parked(acme)
    sandbox.orders["A1004"]["refunded_amount"] = 249.0  # someone refunded it by hand meanwhile
    res = await _decide(acme, call_id)
    assert not sandbox.refunds and "refundable balance" in res.reply
    assert (await one(acme, "select status from tool_calls where id=%s", (call_id,)))["status"] == "refused"


async def test_a_direct_action_is_checked_again_too(acme, sandbox):
    call = await _direct(acme, scope="direct-late")
    sandbox.orders["A1004"]["delivered_days"] = 45  # the refund window closed while it waited
    res = await _decide(acme, call.call_id)
    assert res.status == "refused" and not sandbox.refunds and "30-day" in res.approval["error"]


async def test_a_tool_switched_off_meanwhile_is_not_reported_as_a_denial(acme, sandbox):
    cid, call_id = await _parked(acme)
    await _set_tool(acme, "issue_refund", False)
    try:
        res = await _decide(acme, call_id)
    finally:
        await _set_tool(acme, "issue_refund", True)
    assert not sandbox.refunds and res.action == "escalate"
    assert "wasn't able to approve" not in res.reply and "approved" in res.reply
    h = await one(acme, "select reason_code from handoffs where conversation_id=%s", (cid,))
    assert h["reason_code"] == "tool_unavailable"


async def test_a_decision_nobody_acted_on_is_picked_up(acme, sandbox):
    """The process died between recording the decision and carrying it out."""
    cid, call_id = await _parked(acme)
    direct = await _direct(acme, scope="direct-crash")
    async with tenant_tx(acme) as conn:
        await conn.execute("update tool_calls set status='approved', approver_label='Riley', "
                           "decided_at=now() - interval '10 minutes' where id = any(%s::uuid[])",
                           ([call_id, direct.call_id],))
    sandbox.orders["A1004"]["total"] = 498.0
    await asyncio.gather(recovery.resume_interrupted(acme), recovery.resume_interrupted(acme))
    statuses = await rows(acme, "select status from tool_calls where id = any(%s::uuid[])", ([call_id, direct.call_id],))
    assert [s["status"] for s in statuses] == ["succeeded", "succeeded"]
    assert len(sandbox.refunds) == 2, "each approved call ran once"
    replies = await rows(acme, "select content from messages where conversation_id=%s and role='agent' "
                               "order by created_at", (cid,))
    assert "refund of $249.00" in replies[-1]["content"] and len(replies) == 3


async def test_a_direct_action_whose_process_died_is_settled(acme, sandbox):
    call = await _direct(acme, scope="direct-died")
    async with tenant_tx(acme) as conn:
        await conn.execute("update tool_calls set status='executing', approver_label='Riley', "
                           "created_at=now() - interval '10 minutes' where id=%s", (call.call_id,))
    await recovery.resume_interrupted(acme)
    assert (await one(acme, "select status from tool_calls where id=%s", (call.call_id,)))["status"] == "succeeded"
    assert len(sandbox.refunds) == 1


async def test_a_late_decision_keeps_what_the_conversation_has_learned_since(acme, sandbox):
    """The customer goes on talking while a refund waits; the decision must not undo that."""
    cid, call_id = await _parked(acme)
    proposal = await say(acme, cid, "Also change the address on order A1005 to 22 Pine St, Denver, CO 80203", SAM)
    assert "22 Pine St" in proposal.reply
    await _decide(acme, call_id)
    done = await say(acme, cid, "yes", SAM)
    assert "22 Pine St" in done.reply and sandbox.orders["A1005"]["shipping_address"].startswith("22 Pine St")


async def test_a_card_number_in_an_outside_agents_call_is_not_kept(acme, sandbox):
    _, customer = await start_conversation(acme, "pap", CustomerRef(email=SAM, verified=True))
    async with tenant_tx(acme) as conn:
        rules, tools = await load_active_rules(conn), await layer.load_tools(conn)
    out = await layer.request_tool(
        None, acme, tools["issue_refund"], {"order_id": "A1004", "amount": 249, "reason": "to 4242 4242 4242 4242"},
        rules=rules, ids={"customer_id": customer}, scope="direct-card", source="pap",
        rule_context={"customer": {"verified": True, "email": SAM}, "conversation": {"outside_agent": True}})
    row = await one(acme, "select input from tool_calls where id=%s", (out.call_id,))
    assert row["input"]["reason"] == "to [card number removed]"
