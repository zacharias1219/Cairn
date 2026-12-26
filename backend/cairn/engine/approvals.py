"""The approvals queue for high-tier actions (F5, F11)."""

from __future__ import annotations

import uuid

from cairn.db.core import fetch_one, tenant_tx
from cairn.engine.orchestrator import Emit, TurnResult, continue_after_approval
from cairn.rules.engine import load_active_rules
from cairn.tools import layer


class ApprovalError(ValueError):
    pass


async def decide(tenant_id: uuid.UUID, call_id: uuid.UUID, *, approve: bool, approver_id: uuid.UUID | None,
                 approver_label: str, note: str | None = None, emit: Emit | None = None) -> TurnResult:
    async with tenant_tx(tenant_id) as conn:
        call = await fetch_one(conn, "select * from tool_calls where id=%s for update", (call_id,))
        if call is None:
            raise ApprovalError("not found")
        if call["status"] != "pending_approval":
            raise ApprovalError(f"already {call['status']}")
        await conn.execute("""
            update tool_calls set status=%s, approver_id=%s, approver_label=%s, decided_at=now(), decision_note=%s
            where id=%s""",
            ("approved" if approve else "denied", approver_id, approver_label, note, call_id))
        await conn.execute("""
            insert into admin_audit (tenant_id, actor_id, actor_label, action, target, detail)
            values (%s,%s,%s,%s,%s,%s)""",
            (tenant_id, approver_id, approver_label, "approval.approve" if approve else "approval.deny",
             f"tool_call:{call_id}", {"tool": call["tool_name"], "risk_tier": call["risk_tier"], "note": note}))
    if call["conversation_id"]:
        return await continue_after_approval(tenant_id, call_id, emit=emit)
    if not approve:
        return _direct_result(call_id, "denied", error=note)
    return await run_direct(tenant_id, call_id)


async def run_direct(tenant_id: uuid.UUID, call_id: uuid.UUID) -> TurnResult:
    """Carry out an approved call that came straight from an outside agent, with no conversation around it."""
    async with tenant_tx(tenant_id) as conn:
        rules = await load_active_rules(conn)
        call = await fetch_one(conn, """
            select k.customer_id, k.source, c.email from tool_calls k left join customers c on c.id = k.customer_id
            where k.id=%s""", (call_id,))
    # The customer signed in to the outside agent's session; without one, the identity rules refuse the call.
    context = {"customer": {"verified": bool(call["email"]), "email": call["email"]},
               "conversation": {"channel": call["source"], "outside_agent": call["source"] == "pap"}}
    out = await layer.execute_approved(tenant_id, call_id, rules=rules, rule_context=context,
                                       ids={"customer_id": call["customer_id"]})
    return _direct_result(call_id, out.status, out.output, out.error)


def _direct_result(call_id, status: str, output: dict | None = None, error: str | None = None) -> TurnResult:
    return TurnResult(turn_id="", conversation_id="", status=status, action="tool_call", reply="",
                      approval={"call_id": str(call_id), "status": status, "output": output, "error": error})
