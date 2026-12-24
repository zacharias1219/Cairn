"""Knowledge sources (F6)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from cairn.api.deps import Principal, audit, builder, viewer
from cairn.db.core import fetch_all, fetch_one, tenant_tx
from cairn.knowledge.store import search, upsert_source

router = APIRouter()

@router.get("/knowledge")
async def knowledge_list(p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        rows = await fetch_all(conn, """
            select s.id, s.title, s.kind, s.owner, s.url, s.reviewed_at, s.review_interval_days, s.updated_at,
              length(s.content) as chars,
              (s.reviewed_at + make_interval(days => s.review_interval_days)) as review_due,
              (s.reviewed_at + make_interval(days => s.review_interval_days)) < now() as stale,
              (select count(*) from knowledge_chunks c where c.source_id = s.id) as chunks
            from knowledge_sources s order by s.title""")
    return {"items": rows}


@router.get("/knowledge/search")
async def knowledge_search(q: str, p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        return {"items": [h.as_dict() for h in await search(conn, q, k=5)]}


@router.get("/knowledge/{sid}")
async def knowledge_get(sid: uuid.UUID, p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        s = await fetch_one(conn, "select * from knowledge_sources where id=%s", (sid,))
        if s is None:
            raise HTTPException(404, "source not found")
        s["chunks"] = await fetch_all(conn, "select id, ord, heading, content from knowledge_chunks "
                                            "where source_id=%s order by ord", (sid,))
    return s


class SourceBody(BaseModel):
    title: str = Field(min_length=2)
    content: str = Field(min_length=10)
    owner: str = Field(min_length=2)
    kind: str = Field(default="policy", pattern="^(policy|faq|doc)$")
    url: str | None = None
    review_interval_days: int = 90


@router.post("/knowledge")
async def knowledge_create(body: SourceBody, p: Principal = Depends(builder)):
    async with tenant_tx(p.tenant_id) as conn:
        s = await upsert_source(conn, p.tenant_id, **body.model_dump())
        await audit(conn, p, "knowledge.create", f"source:{s['id']}", {"title": body.title})
    return s


@router.put("/knowledge/{sid}")
async def knowledge_update(sid: uuid.UUID, body: SourceBody, p: Principal = Depends(builder)):
    async with tenant_tx(p.tenant_id) as conn:
        s = await upsert_source(conn, p.tenant_id, source_id=sid, **body.model_dump())
        await audit(conn, p, "knowledge.update", f"source:{sid}", {"title": body.title})
    return s


@router.post("/knowledge/{sid}/review")
async def knowledge_review(sid: uuid.UUID, p: Principal = Depends(builder)):
    async with tenant_tx(p.tenant_id) as conn:
        await conn.execute("update knowledge_sources set reviewed_at=now() where id=%s", (sid,))
        await audit(conn, p, "knowledge.review", f"source:{sid}")
    return {"ok": True}


@router.delete("/knowledge/{sid}")
async def knowledge_delete(sid: uuid.UUID, p: Principal = Depends(builder)):
    async with tenant_tx(p.tenant_id) as conn:
        s = await fetch_one(conn, "delete from knowledge_sources where id=%s returning title", (sid,))
        await audit(conn, p, "knowledge.delete", f"source:{sid}", {"title": (s or {}).get("title")})
    return {"ok": True}
