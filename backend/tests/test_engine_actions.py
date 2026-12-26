"""An action is never lost, never doubled, and never misreported."""

from __future__ import annotations

import pytest

from cairn.db.core import tenant_tx
from cairn.engine.orchestrator import SimulatedCrash, resume_turn
from cairn.rules.engine import load_active_rules
from cairn.tools import layer
from cairn.tools.transport import CallRejected

from .helpers import new_conversation, one, rows, say

MAYA = "maya.chen@example.com"
SAM = "sam.patel@example.com"
REFUND = {"order_id": "A1004", "amount": 20, "reason": "scratched"}


class Wire:
    """A transport whose answers can get lost on the way back."""

    def __init__(self, box, lose=0, before=None, output=None):
        self.box, self.lose, self.before, self.output, self.keys = box, lose, before, output, []

    async def call(self, spec, args, key, tenant_id):
        if spec.is_write:
            self.keys.append(key)
            if self.before:
                await self.before(spec, key)
        out = self.box.handle({"method": "tools/call", "params": {"name": spec.name, "arguments": args,
                                                                  "_meta": {"idempotency_key": key}}})["result"]
        if spec.is_write and self.lose:
            self.lose -= 1
            raise TimeoutError("no answer")
        if spec.is_write and self.output is not None:
            return self.output, False
        return out["structuredContent"], out["isError"]


async def ask(tid, tool, args, *, scope, transport=None, email=SAM):
    async with tenant_tx(tid) as conn:
        rules, tools = await load_active_rules(conn), await layer.load_tools(conn)
    kw = {"transport_for": lambda _spec: transport} if transport else {}
    return await layer.request_tool(None, tid, tools[tool], args, rules=rules, ids={}, scope=scope,
                                    rule_context={"customer": {"verified": True, "email": email}}, **kw)


@pytest.fixture
def lossy(monkeypatch, sandbox):
    """Conversations in this test talk to the store over a wire that loses ``n`` answers."""
    from cairn.engine.orchestrator import TurnContext

    def use(**kw):
        wire = Wire(sandbox, **kw)
        monkeypatch.setattr(TurnContext, "transport", lambda self, spec: wire)
        return wire
    return use


# --------------------------------------------------- the trail comes first

async def test_the_intent_is_committed_before_the_call_leaves(acme, sandbox):
    seen = []

    async def before(spec, key):
        seen.append(await one(acme, "select status, input from tool_calls where idempotency_key=%s", (key,)))
    await ask(acme, "issue_refund", REFUND, scope="intent", transport=Wire(sandbox, before=before))
    assert seen[0]["status"] == "executing" and seen[0]["input"] == REFUND


async def test_no_transaction_is_open_while_the_outside_system_works(acme, sandbox):
    from cairn.db.core import fetch_one, system_tx

    seen = []

    async def before(spec, key):
        async with system_tx() as conn:
            seen.append((await fetch_one(conn, "select count(*) as n from pg_stat_activity where datname="
                                               "current_database() and state like 'idle in transaction%'"))["n"])
    await ask(acme, "issue_refund", REFUND, scope="no-tx", transport=Wire(sandbox, before=before))
    assert seen == [0]


async def test_a_process_killed_mid_refund_finishes_it_once(acme, sandbox, lossy):
    import asyncio

    async def die(spec, key):
        sandbox.handle({"method": "tools/call", "params": {"name": spec.name, "arguments": REFUND_84, "_meta": {
            "idempotency_key": key}}})
        raise asyncio.CancelledError
    REFUND_84 = {"order_id": "A1001", "amount": 84.0, "reason": "Customer requested a refund via support"}
    cid = await new_conversation(acme, MAYA)
    await say(acme, cid, "I'd like a refund for order A1001", MAYA)
    wire = lossy(before=die)
    with pytest.raises(asyncio.CancelledError):
        await say(acme, cid, "yes", MAYA)
    row = await one(acme, "select status from tool_calls where conversation_id=%s and tool_name='issue_refund'", (cid,))
    assert row["status"] == "executing" and len(sandbox.refunds) == 1, "the refund ran and the trail shows it"
    wire.before = None
    turn = await one(acme, "select id from turns where conversation_id=%s order by seq desc limit 1", (cid,))
    res = await resume_turn(acme, turn["id"])
    assert "issued a refund of $84.00" in res.reply and len(sandbox.refunds) == 1


# --------------------------------------------------------- unknown outcomes

async def test_a_lost_answer_is_asked_for_again_with_the_same_key(acme, sandbox):
    wire = Wire(sandbox, lose=1)
    out = await ask(acme, "issue_refund", REFUND, scope="lost-once", transport=wire)
    assert out.status == "succeeded" and len(sandbox.refunds) == 1
    assert len(wire.keys) == 2 and len(set(wire.keys)) == 1


async def test_an_unconfirmed_refund_is_told_truthfully_and_escalated(acme, sandbox, lossy):
    cid = await new_conversation(acme, MAYA)
    await say(acme, cid, "I'd like a refund for order A1001", MAYA)
    lossy(lose=9)
    res = await say(acme, cid, "yes", MAYA)
    assert len(sandbox.refunds) == 1, "it did happen"
    assert res.action == "escalate" and "haven't made any changes" not in res.reply
    assert "haven't had confirmation" in res.reply and "$84.00" in res.reply
    row = await one(acme, "select status from tool_calls where conversation_id=%s and tool_name='issue_refund'", (cid,))
    assert row["status"] == "unknown"
    h = await one(acme, "select reason_code from handoffs where conversation_id=%s", (cid,))
    assert h["reason_code"] == "action_unconfirmed"


async def test_a_reply_in_the_wrong_shape_is_unknown_for_writes_only(acme, sandbox):
    out = await ask(acme, "issue_refund", REFUND, scope="shape", transport=Wire(sandbox, output={"ok": "yes"}))
    assert out.status == "unknown" and out.output == {"ok": "yes"}


async def test_a_rejected_call_is_failed_unless_an_earlier_try_may_have_run(acme, sandbox):
    class Rejects(Wire):
        first = None

        async def call(self, spec, args, key, tenant_id):
            if spec.is_write:
                if self.first:
                    err, self.first = self.first, None
                    raise err
                raise CallRejected("refused")
            return await super().call(spec, args, key, tenant_id)
    assert (await ask(acme, "issue_refund", REFUND, scope="rej1", transport=Rejects(sandbox))).status == "failed"
    after_timeout = Rejects(sandbox)
    after_timeout.first = TimeoutError()
    assert (await ask(acme, "issue_refund", REFUND, scope="rej2", transport=after_timeout)).status == "unknown"


# ------------------------------------------------- once per request, not once ever

async def test_the_same_confirmation_acts_once_however_the_reason_is_worded(acme, sandbox):
    a = await ask(acme, "issue_refund", REFUND, scope="confirm-1")
    b = await ask(acme, "issue_refund", {**REFUND, "reason": "The tent arrived scratched"}, scope="confirm-1")
    assert a.status == b.status == "succeeded" and b.deduplicated and len(sandbox.refunds) == 1


async def test_two_simultaneous_retries_act_once(acme, sandbox):
    import asyncio

    outs = await asyncio.gather(*[ask(acme, "issue_refund", REFUND, scope="double-click") for _ in range(3)])
    assert {o.status for o in outs} == {"succeeded"} and len(sandbox.refunds) == 1


async def test_a_new_confirmed_request_acts_again(acme, sandbox):
    sandbox.orders["A1001"]["total"] = 90.0
    cid = await new_conversation(acme, MAYA)
    for _ in range(2):
        await say(acme, cid, "Please refund $20 on order A1001", MAYA)
        res = await say(acme, cid, "yes", MAYA)
        assert "refund of $20.00" in res.reply
    assert [r["amount"] for r in sandbox.refunds] == [20, 20]


async def test_an_address_can_be_changed_back(acme, sandbox):
    a, b = "22 Pine St, Denver, CO 80203", "9 Elm Ave, Austin, TX 78701"
    cid = await new_conversation(acme, SAM)
    for address in (a, b, a):
        await say(acme, cid, f"Change the address on order A1005 to {address}", SAM)
        await say(acme, cid, "yes", SAM)
        assert sandbox.orders["A1005"]["shipping_address"] == address


async def test_reads_are_always_fresh(acme, sandbox):
    first = await ask(acme, "lookup_order", {"order_id": "A1002"}, scope="session")
    sandbox.orders["A1002"]["status"] = "delivered"
    second = await ask(acme, "lookup_order", {"order_id": "A1002"}, scope="session")
    assert (first.output["status"], second.output["status"]) == ("shipped", "delivered")


async def test_saying_yes_twice_refunds_once(acme, sandbox):
    cid = await new_conversation(acme, MAYA)
    await say(acme, cid, "I'd like a refund for order A1001", MAYA)
    await say(acme, cid, "yes", MAYA)
    await say(acme, cid, "yes", MAYA)
    assert len(sandbox.refunds) == 1
    calls = await rows(acme, "select status from tool_calls where conversation_id=%s and tool_name='issue_refund'", (cid,))
    assert [c["status"] for c in calls] == ["succeeded"]


async def test_a_crash_between_the_action_and_the_reply_does_not_repeat_it(acme, sandbox):
    cid = await new_conversation(acme, MAYA)
    await say(acme, cid, "I'd like a refund for order A1001", MAYA)
    with pytest.raises(SimulatedCrash):
        await say(acme, cid, "yes", MAYA, inject={"crash_after": "execute_pending"})
    turn = await one(acme, "select id from turns where conversation_id=%s order by seq desc limit 1", (cid,))
    res = await resume_turn(acme, turn["id"])
    assert "refund of $84.00" in res.reply and len(sandbox.refunds) == 1
