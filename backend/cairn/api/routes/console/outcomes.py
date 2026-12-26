"""Outcomes and billing (F9, section 13)."""

from __future__ import annotations

import datetime as dt
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query

from cairn.api.deps import Principal, viewer
from cairn.db.core import fetch_all, fetch_one, tenant_tx
from cairn.outcomes.billing import statement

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
async def billing(month: str | None = Query(None, pattern=r"^20\d\d-(0[1-9]|1[0-2])$"), p: Principal = Depends(viewer)):
    """The statement for one month (YYYY-MM), this month by default."""
    async with tenant_tx(p.tenant_id) as conn:
        return await statement(conn, p.tenant_id, dt.date.fromisoformat(f"{month}-01") if month else None)
