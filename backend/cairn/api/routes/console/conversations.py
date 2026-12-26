"""Conversations and the trail behind every turn (F10, F11)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints

from cairn.api.deps import Principal, audit, builder, viewer
from cairn.db.core import fetch_all, fetch_one, tenant_tx
from cairn.engine import handoff
from cairn.jobs.queue import enqueue
from cairn.outcomes.engine import close_conversation
from cairn.security.pii import mask_obj

router = APIRouter()

@router.get("/conversations")
async def conversations(status: str | None = None, channel: str | None = None, outcome: str | None = None,
                        q: str | None = None, include_test: bool = False, limit: int = Query(50, le=200),
                        offset: int = 0, p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        rows = await fetch_all(conn, """
            select c.id, c.channel, c.status, c.intent, c.subject, c.started_at, c.last_activity_at, c.ended_at,
              c.is_test, cu.display_name, cu.email, o.type as outcome, o.status as outcome_status, o.billable,
              (select count(*) from messages m where m.conversation_id=c.id) as message_count,
              (select content from messages m where m.conversation_id=c.id and m.role in ('customer','outside_agent')
               order by created_at limit 1) as first_message,
              (select count(*) from supervisor_verdicts v where v.conversation_id=c.id and v.verdict<>'approve') as interventions,
              (select coalesce(sum(cost_usd),0) from turns t where t.conversation_id=c.id) as cost_usd
            from conversations c left join customers cu on cu.id=c.customer_id
            left join outcomes o on o.conversation_id=c.id
            where (%(test)s or not c.is_test)
              and (%(status)s::text is null or c.status=%(status)s)
              and (%(channel)s::text is null or c.channel=%(channel)s)
              and (%(outcome)s::text is null or o.type=%(outcome)s)
              and (%(q)s::text is null or cu.email ilike '%%'||%(q)s||'%%' or c.intent ilike '%%'||%(q)s||'%%'
                   or exists (select 1 from messages m where m.conversation_id=c.id and m.content ilike '%%'||%(q)s||'%%'))
            order by c.last_activity_at desc limit %(limit)s offset %(offset)s""",
            {"test": include_test, "status": status, "channel": channel, "outcome": outcome, "q": q or None,
             "limit": limit, "offset": offset})
        total = await fetch_one(conn, "select count(*) as n from conversations where (%s or not is_test)", (include_test,))
    return {"items": rows, "total": total["n"]}


async def trail_for(conn, turn_ids: list) -> dict[str, dict]:
    """Everything recorded about these turns, with personal data masked in the calls as it is in the steps."""
    traces = await fetch_all(conn, "select * from turn_traces where turn_id = any(%s) order by turn_id, seq", (turn_ids,))
    verdicts = await fetch_all(conn, "select * from supervisor_verdicts where turn_id = any(%s) order by created_at",
                               (turn_ids,))
    rules = await fetch_all(conn, "select * from rule_decisions where turn_id = any(%s) order by created_at", (turn_ids,))
    calls = await fetch_all(conn, "select id, turn_id, tool_name, risk_tier, input, output, status, idempotency_key, "
                                  "approver_label, decided_at, decision_note, error, latency_ms, created_at "
                                  "from tool_calls where turn_id = any(%s) order by created_at", (turn_ids,))
    calls = [{**c, **mask_obj({k: c[k] for k in ("input", "output", "error", "decision_note")})} for c in calls]
    out: dict[str, dict] = {str(t): {"steps": [], "verdicts": [], "rules": [], "tool_calls": []} for t in turn_ids}
    for k, rows in (("steps", traces), ("verdicts", verdicts), ("rules", rules), ("tool_calls", calls)):
        for r in rows:
            out[str(r["turn_id"])][k].append(r)
    return out


@router.get("/conversations/{cid}")
async def conversation(cid: uuid.UUID, p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        c = await fetch_one(conn, """
            select c.*, cu.display_name, cu.email, cu.memory_consent from conversations c
            left join customers cu on cu.id=c.customer_id where c.id=%s""", (cid,))
        if c is None:
            raise HTTPException(404, "conversation not found")
        msgs = await fetch_all(conn, "select id, turn_id, role, channel, content, metadata, created_at from messages "
                                     "where conversation_id=%s order by created_at", (cid,))
        turns = await fetch_all(conn, "select * from turns where conversation_id=%s order by seq", (cid,))
        trail = await trail_for(conn, [t["id"] for t in turns])
        outcome = await fetch_one(conn, "select * from outcomes where conversation_id=%s", (cid,))
        handoffs = await fetch_all(conn, "select id, reason_code, reason, destination, delivery_status, error, external_ref, created_at "
                                         "from handoffs where conversation_id=%s", (cid,))
        signals = await fetch_all(conn, "select kind, value, comment, created_at from customer_signals "
                                        "where conversation_id=%s", (cid,))
    c.pop("state", None)
    for t in turns:
        t["trail"] = trail[str(t["id"])]
    return {"conversation": c, "messages": msgs, "turns": turns, "outcome": outcome, "handoffs": handoffs,
            "signals": signals}


@router.post("/conversations/{cid}/close")
async def close(cid: uuid.UUID, p: Principal = Depends(builder)):
    o = await close_conversation(p.tenant_id, cid, "closed by operator")
    async with tenant_tx(p.tenant_id) as conn:
        await enqueue(conn, p.tenant_id, "remember", {"conversation_id": str(cid)})
        await audit(conn, p, "conversation.close", f"conversation:{cid}")
    return o


class HumanReply(BaseModel):
    text: Annotated[str, StringConstraints(strip_whitespace=True)] = Field(min_length=1, max_length=8000)


@router.post("/conversations/{cid}/reply")
async def reply(cid: uuid.UUID, body: HumanReply, p: Principal = Depends(builder)):
    """A person answers the customer. The AI stays out until the conversation is released."""
    try:
        return await handoff.human_reply(p.tenant_id, cid, body.text, p.label, actor_id=p.user_id)
    except LookupError as e:
        raise HTTPException(404, "conversation not found") from e
    except handoff.HandoffError as e:
        raise HTTPException(409, str(e)) from e


@router.post("/conversations/{cid}/release")
async def release(cid: uuid.UUID, p: Principal = Depends(builder)):
    """Give an escalated conversation back to the AI."""
    try:
        return await handoff.release(p.tenant_id, cid, p.label, actor_id=p.user_id)
    except LookupError as e:
        raise HTTPException(404, "conversation not found") from e
    except handoff.HandoffError as e:
        raise HTTPException(409, str(e)) from e


@router.get("/turns/{tid}")
async def turn(tid: uuid.UUID, p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        t = await fetch_one(conn, "select * from turns where id=%s", (tid,))
        if t is None:
            raise HTTPException(404, "turn not found")
        t["trail"] = (await trail_for(conn, [tid]))[str(tid)]
        t["messages"] = await fetch_all(conn, "select role, content, metadata, created_at from messages "
                                              "where turn_id=%s order by created_at", (tid,))
    return t
