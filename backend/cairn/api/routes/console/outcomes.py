"""Outcomes and billing (F9, section 13)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query

from cairn.api.deps import Principal, viewer
from cairn.db.core import fetch_all, fetch_one, tenant_tx
from cairn.outcomes.engine import PLAN_FEES, PLAN_RATES

router = APIRouter()

@router.get("/outcomes")
async def outcomes(status: str | None = None, billable: bool | None = None, limit: int = Query(100, le=500),
                   p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        rows = await fetch_all(conn, """
            select o.*, c.subject from outcomes o left join conversations c on c.id=o.conversation_id
            where not o.is_test and (%(s)s::text is null or o.status=%(s)s) and (%(b)s::bool is null or o.billable=%(b)s)
            order by o.ended_at desc limit %(l)s""", {"s": status, "b": billable, "l": limit})
    return {"items": rows}


@router.get("/outcomes/{oid}")
async def outcome(oid: uuid.UUID, p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        o = await fetch_one(conn, "select * from outcomes where id=%s", (oid,))
    if o is None:
        raise HTTPException(404, "outcome not found")
    return o


@router.get("/billing")
async def billing(p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        t = await fetch_one(conn, "select plan, settings from tenants where id=%s", (p.tenant_id,))
        month = await fetch_one(conn, """
            select count(*) filter (where billable) as billable, coalesce(sum(amount_usd),0) as usage_usd,
              count(*) filter (where status='final' and not billable) as free,
              count(*) filter (where status='pending') as pending
            from outcomes where not is_test and date_trunc('month', ended_at) = date_trunc('month', now())""")
        reasons = await fetch_all(conn, """
            select coalesce(nonbillable_reason, 'billable') as reason, count(*) as n from outcomes
            where not is_test and status='final' and date_trunc('month', ended_at) = date_trunc('month', now())
            group by 1 order by n desc""")
    plan = t["plan"]
    fee = PLAN_FEES.get(plan, 0)
    return {"plan": plan, "platform_fee_usd": fee, "rate_per_resolution_usd": PLAN_RATES.get(plan),
            "monthly_cap_usd": (t["settings"] or {}).get("monthly_cap_usd"), "month": month,
            "estimated_invoice_usd": round(fee + float(month["usage_usd"]), 2), "nonbillable_reasons": reasons,
            "rate_card": [
                {"plan": "Pilot", "duration": "90 days", "platform_fee": 1000, "per_resolution": 1.25,
                 "includes": "One workflow, one channel, one integration"},
                {"plan": "Growth", "platform_fee": 2000, "per_resolution": 1.00,
                 "includes": "Up to five workflows, chat and email, PAP gateway, three integrations"},
                {"plan": "Scale", "platform_fee": None, "per_resolution": None,
                 "includes": "SSO, data residency, support commitments"},
            ]}
