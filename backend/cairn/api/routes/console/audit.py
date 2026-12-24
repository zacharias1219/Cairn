"""Audit-trail search and export (F10), and the admin action log (F16)."""

from __future__ import annotations

import csv
import io
import json
import uuid

from fastapi import APIRouter, Depends, Query, Response

from cairn.api.deps import Principal, audit, viewer
from cairn.db.core import fetch_all, tenant_tx

router = APIRouter()

@router.get("/audit/search")
async def audit_search(customer: str | None = None, conversation: uuid.UUID | None = None, rule: str | None = None,
                       tool: str | None = None, limit: int = Query(100, le=1000), p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        rows = await fetch_all(conn, """
            select t.id as trace_id, t.created_at, t.conversation_id, t.turn_id, t.step, t.kind, t.summary, t.model,
              t.latency_ms, t.cost_usd, cu.email
            from turn_traces t left join customers cu on cu.id = t.customer_id
            where (%(conv)s::uuid is null or t.conversation_id = %(conv)s)
              and (%(cust)s::text is null or cu.email ilike '%%'||%(cust)s||'%%' or t.customer_id::text = %(cust)s)
              and (%(rule)s::text is null or exists (select 1 from rule_decisions d where d.turn_id=t.turn_id
                   and d.rule_key=%(rule)s and d.outcome <> 'allow') and t.kind in ('rules','plan','tool'))
              and (%(tool)s::text is null or exists (select 1 from tool_calls c where c.turn_id=t.turn_id
                   and c.tool_name=%(tool)s) and t.kind in ('plan','tool'))
            order by t.created_at desc limit %(limit)s""",
            {"conv": conversation, "cust": customer, "rule": rule, "tool": tool, "limit": limit})
    return {"items": rows}


@router.get("/audit/export")
async def audit_export(format: str = "json", conversation: uuid.UUID | None = None, customer: uuid.UUID | None = None,
                       p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        rows = await fetch_all(conn, """
            select t.created_at, t.conversation_id, t.turn_id, t.seq, t.step, t.kind, t.summary, t.model,
              t.latency_ms, t.input_tokens, t.output_tokens, t.cost_usd, t.input, t.output
            from turn_traces t
            where (%(conv)s::uuid is null or t.conversation_id=%(conv)s)
              and (%(cust)s::uuid is null or t.customer_id=%(cust)s)
            order by t.created_at, t.seq limit 20000""", {"conv": conversation, "cust": customer})
        await audit(conn, p, "audit.export", f"conversation:{conversation}" if conversation else "all",
                    {"format": format, "rows": len(rows)})
    if format == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        cols = list(rows[0].keys()) if rows else ["created_at"]
        w.writerow(cols)
        for r in rows:
            w.writerow([json.dumps(r[c], default=str) if isinstance(r[c], (dict, list)) else r[c] for c in cols])
        return Response(buf.getvalue(), media_type="text/csv",
                        headers={"content-disposition": "attachment; filename=cairn-trail.csv"})
    return Response(json.dumps(rows, default=str, indent=1), media_type="application/json",
                    headers={"content-disposition": "attachment; filename=cairn-trail.json"})


@router.get("/audit-log")
async def audit_log(limit: int = Query(200, le=1000), p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        return {"items": await fetch_all(conn, "select * from admin_audit order by at desc limit %s", (limit,))}
