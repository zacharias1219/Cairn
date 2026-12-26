"""The approvals queue for high-tier actions (F5, F11)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from cairn.api.deps import Principal, person_builder, viewer
from cairn.db.core import fetch_all, fetch_one, tenant_tx
from cairn.engine import approvals

router = APIRouter()

@router.get("/approvals")
async def approvals_list(status: str = "pending_approval", p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        rows = await fetch_all(conn, """
            select tc.*, cu.email, cu.display_name, c.channel, c.intent,
              (select json_agg(json_build_object('role', m.role, 'content', m.content, 'at', m.created_at)
                               order by m.created_at)
               from messages m where m.conversation_id = tc.conversation_id) as transcript,
              (select json_agg(json_build_object('rule_key', d.rule_key, 'outcome', d.outcome, 'message', d.message))
               from rule_decisions d where d.turn_id = tc.turn_id and d.tool = tc.tool_name and d.outcome <> 'allow') as rules,
              (select t.description from tools t where t.name = tc.tool_name) as tool_description
            from tool_calls tc
            left join conversations c on c.id = tc.conversation_id
            left join customers cu on cu.id = tc.customer_id
            where not coalesce(c.is_test, false)
              and ((%(s)s = 'all' and tc.status in ('pending_approval','approved','denied','succeeded')
                    and (tc.approver_label is not null or tc.status='pending_approval'))
                   or tc.status = %(s)s)
            order by tc.created_at desc limit 200""", {"s": status})
    return {"items": rows}


class Decision(BaseModel):
    approve: bool
    note: str | None = None


@router.post("/approvals/{call_id}")
async def approvals_decide(call_id: uuid.UUID, body: Decision, p: Principal = Depends(person_builder)):
    from cairn.api.realtime import hub

    async with tenant_tx(p.tenant_id) as conn:
        call = await fetch_one(conn, "select conversation_id from tool_calls where id=%s", (call_id,))
    if call is None:
        raise HTTPException(404, "not found")
    try:
        res = await approvals.decide(p.tenant_id, call_id, approve=body.approve, approver_id=p.user_id,
                                     approver_label=p.label, note=body.note,
                                     emit=hub.emitter(str(call["conversation_id"])))
    except approvals.ApprovalError as e:
        raise HTTPException(409, str(e)) from e
    return res.__dict__
