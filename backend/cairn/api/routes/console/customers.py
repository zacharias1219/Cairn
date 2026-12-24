"""Customers, consent, export and erasure (F7)."""

from __future__ import annotations

import json
import uuid

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel

from cairn.api.deps import Principal, admin, audit, builder, viewer
from cairn.db.core import fetch_all, fetch_one, tenant_tx
from cairn.memory.store import erase_customer, export_customer

router = APIRouter()

@router.get("/customers")
async def customers(q: str | None = None, p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        rows = await fetch_all(conn, """
            select cu.*, (select count(*) from conversations c where c.customer_id=cu.id and not c.is_test) as conversations,
              (select count(*) from memory_items m where m.customer_id=cu.id) as memory_items
            from customers cu
            where %(q)s::text is null or cu.email ilike '%%'||%(q)s||'%%' or cu.display_name ilike '%%'||%(q)s||'%%'
            order by cu.last_seen_at desc limit 100""", {"q": q or None})
    return {"items": rows}


@router.get("/customers/{cid}")
async def customer(cid: uuid.UUID, p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        cu = await fetch_one(conn, "select * from customers where id=%s", (cid,))
        if cu is None:
            raise HTTPException(404, "customer not found")
        cu["memory"] = await fetch_all(conn, "select id, kind, content, source_conversation_id, created_at "
                                             "from memory_items where customer_id=%s order by created_at desc", (cid,))
        cu["conversations"] = await fetch_all(conn, """
            select c.id, c.channel, c.status, c.intent, c.started_at, o.type as outcome from conversations c
            left join outcomes o on o.conversation_id=c.id where c.customer_id=%s order by c.started_at desc""", (cid,))
        cu["pap_sessions"] = await fetch_all(conn, "select id, agent_identity, mode, scopes, created_at, revoked_at "
                                                   "from pap_sessions where customer_id=%s", (cid,))
    return cu


class Consent(BaseModel):
    memory_consent: bool


@router.patch("/customers/{cid}")
async def customer_consent(cid: uuid.UUID, body: Consent, p: Principal = Depends(builder)):
    async with tenant_tx(p.tenant_id) as conn:
        await conn.execute("update customers set memory_consent=%s where id=%s", (body.memory_consent, cid))
        await audit(conn, p, "privacy.consent", f"customer:{cid}", body.model_dump())
    return {"ok": True}


@router.get("/customers/{cid}/export")
async def customer_export(cid: uuid.UUID, p: Principal = Depends(admin)):
    data = await export_customer(p.tenant_id, cid)
    async with tenant_tx(p.tenant_id) as conn:
        await audit(conn, p, "privacy.export", f"customer:{cid}")
    return Response(json.dumps(data, default=str, indent=2), media_type="application/json",
                    headers={"content-disposition": f"attachment; filename=customer-{cid}.json"})


@router.post("/customers/{cid}/erase")
async def customer_erase(cid: uuid.UUID, p: Principal = Depends(admin)):
    async with tenant_tx(p.tenant_id) as conn:
        exists = await fetch_one(conn, "select 1 from customers where id=%s", (cid,))
    if not exists:
        raise HTTPException(404, "customer not found")
    return await erase_customer(p.tenant_id, cid, p.label)


@router.get("/erasures")
async def erasures(p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        return {"items": await fetch_all(conn, "select * from erasure_requests order by requested_at desc")}
