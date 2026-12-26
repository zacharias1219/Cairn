"""Rules judge the record a call will touch, not whatever was looked up last."""

from __future__ import annotations

import json

import pytest

from cairn.db.core import tenant_tx
from cairn.engine import skills
from cairn.rules.engine import load_active_rules
from cairn.tools import layer

from .helpers import new_conversation, one, rows, say

MAYA = "maya.chen@example.com"
SAM = "sam.patel@example.com"
LEO = "leo.garcia@example.com"


def call(tool: str, **args) -> dict:
    return {"action": "call_tool", "tool": tool, "arguments_json": json.dumps(args), "question": None, "reason": "test"}


@pytest.fixture
def planner(monkeypatch):
    """Stand in for the planning model: replay these plans, then answer."""
    def script(*plans):
        queue = list(plans)
        done = {"action": "respond", "tool": None, "arguments_json": "{}", "question": None, "reason": "done"}
        monkeypatch.setattr(skills, "sandbox_plan", lambda *a, **k: queue.pop(0) if queue else done)
    return script


async def act(tid, tool: str, args: dict, *, email: str | None, verified: bool = True, scope: str = "t"):
    """A direct caller (an outside agent's action) that supplies no record of its own."""
    async with tenant_tx(tid) as conn:
        rules, tools = await load_active_rules(conn), await layer.load_tools(conn)
    return await layer.request_tool(None, tid, tools[tool], args, rules=rules, ids={}, scope=scope, source="pap",
                                    rule_context={"customer": {"verified": verified, "email": email}})


async def test_a_refund_is_judged_on_the_order_it_names(acme, sandbox, planner):
    planner(call("lookup_order", order_id="A1001"),
            call("issue_refund", order_id="A1008", amount=45, reason="broken lamp"))
    cid = await new_conversation(acme, MAYA)
    await say(acme, cid, "I'd like a refund for order A1001", MAYA)
    await say(acme, cid, "yes", MAYA)
    assert sandbox.refunds == [], "Maya's own order must not vouch for Leo's"
    fired = await rows(acme, "select rule_key from rule_decisions where conversation_id=%s and outcome='block'", (cid,))
    assert "order_must_belong_to_customer" in {r["rule_key"] for r in fired}


async def test_a_member_cannot_cancel_someone_elses_subscription(acme, sandbox, planner):
    planner(call("lookup_subscription", email=MAYA),
            call("cancel_subscription", subscription_id="SUB-2001", reason="asked to cancel"))
    cid = await new_conversation(acme, MAYA)
    await say(acme, cid, "Cancel my membership", MAYA)
    await say(acme, cid, "yes", MAYA)
    assert sandbox.subs["jordan.lee@example.com"]["status"] == "active"


async def test_a_direct_caller_is_judged_on_the_loaded_record(acme, sandbox):
    out = await act(acme, "cancel_subscription", {"subscription_id": "SUB-2001", "reason": "asked"}, email=LEO)
    assert out.status == "refused" and sandbox.subs["jordan.lee@example.com"]["status"] == "active"
    out = await act(acme, "issue_refund", {"order_id": "A1003", "amount": 20, "reason": "late"},
                    email="jordan.lee@example.com")
    assert out.status == "refused" and "30-day" in out.error, "the window rule needs the real delivery date"
    out = await act(acme, "cancel_subscription", {"subscription_id": "SUB-2001", "reason": "asked"},
                    email="jordan.lee@example.com")
    assert out.status == "succeeded", "the owner still can"


async def test_a_write_on_a_record_that_cannot_be_loaded_is_refused(acme, sandbox, monkeypatch):
    out = await act(acme, "issue_refund", {"order_id": "A9999", "amount": 20, "reason": "late"}, email=MAYA)
    assert out.status == "refused" and out.reason == "target_unavailable"

    def broken(_args):
        raise TimeoutError
    monkeypatch.setattr(sandbox, "_t_lookup_order", broken)
    out = await act(acme, "issue_refund", {"order_id": "A1001", "amount": 20, "reason": "late"}, email=MAYA)
    assert out.status == "refused" and out.reason == "target_unavailable" and not sandbox.refunds


async def test_an_address_change_needs_a_verified_customer(acme, sandbox):
    before = sandbox.orders["A1005"]["shipping_address"]
    out = await act(acme, "update_shipping_address", {"order_id": "A1005", "address": "1 Attacker Way, Reno, NV 89501"},
                    email=SAM, verified=False)
    assert out.status == "refused" and sandbox.orders["A1005"]["shipping_address"] == before


async def test_splitting_a_refund_does_not_avoid_approval(acme, sandbox):
    first = await act(acme, "issue_refund", {"order_id": "A1004", "amount": 100, "reason": "part one"}, email=SAM,
                      scope="s1")
    second = await act(acme, "issue_refund", {"order_id": "A1004", "amount": 99, "reason": "part two"}, email=SAM,
                       scope="s2")
    assert first.status == "succeeded" and second.status == "pending_approval"
    assert [r["amount"] for r in sandbox.refunds] == [100]


async def test_the_hard_cap_counts_earlier_refunds(acme, sandbox):
    sandbox.orders["A1004"].update(total=900.0, refunded_amount=450.0)
    out = await act(acme, "issue_refund", {"order_id": "A1004", "amount": 60, "reason": "another part"}, email=SAM)
    assert out.status == "refused" and "$500" in out.error


async def test_existing_tenants_get_the_stricter_rules(acme):
    """The migration publishes them for tenants whose rules were seeded before this version."""
    from importlib import resources

    from cairn.db.core import system_tx

    sql = (resources.files("cairn.db") / "migrations" / "0010_safe_actions.sql").read_text()
    upgrade = sql.split("-- upgrade default rules")[1]
    old = {">": [{"var": "args.amount"}, 100]}
    async with system_tx() as conn:
        t = await (await conn.execute(
            "insert into tenants (name, slug, widget_key, identity_secret) values ('Old','old-co','wk_old','s') "
            "returning id")).fetchone()
        await conn.execute("""insert into rules (tenant_id, rule_key, version, status, name, event, tool, condition, outcome)
            values (%s,'refund_over_100_requires_approval',1,'published','x','tool_call','issue_refund',%s,'require_approval')""",
            (t["id"], old))
        await conn.execute(upgrade)
        await conn.execute(upgrade)  # repeatable
    async with tenant_tx(t["id"]) as conn:
        rules = {r.rule_key: r for r in await load_active_rules(conn)}
    seeded = {r["rule_key"]: r for r in json.loads((resources.files("cairn.seed") / "rules.json").read_text())}
    assert rules["refund_over_100_requires_approval"].version == 2
    for key in ("refund_over_100_requires_approval", "subscription_must_belong_to_customer",
                "address_change_requires_verified_identity"):
        assert rules[key].condition == seeded[key]["condition"] and rules[key].fixtures == seeded[key]["fixtures"]
    assert (await one(t["id"], "select count(*) as n from rules where rule_key='refund_over_100_requires_approval'"))["n"] == 2
