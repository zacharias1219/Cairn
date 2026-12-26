"""Knowledge sources (F6)."""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from cairn.api.deps import Principal, audit, builder, viewer
from cairn.db.core import fetch_all, fetch_one, tenant_tx
from cairn.knowledge import drafts, store
from cairn.knowledge.store import search, upsert_source

router = APIRouter()


@router.get("/knowledge")
async def knowledge_list(p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        rows = await fetch_all(conn, """
            select s.id, s.title, s.kind, s.owner, s.url, s.version, s.reviewed_at, s.review_interval_days, s.updated_at,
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


# -------------------------------------------------------------------- drafts

@router.get("/knowledge/drafts")
async def draft_list(status: Literal["pending", "approved", "rejected"] = "pending", p: Principal = Depends(viewer)):
    """Articles proposed from questions no source covered and a person answered."""
    async with tenant_tx(p.tenant_id) as conn:
        return {"items": await fetch_all(conn, """
            select id, status, question, title, content, conversation_id, source_id, approver_label as decided_by, note,
              created_at, decided_at
            from article_drafts where status=%s order by created_at desc limit 200""", (status,))}


class ApproveBody(BaseModel):
    owner: str = Field(min_length=2, max_length=200)
    review_interval_days: int = Field(default=90, ge=1, le=3650)
    title: str | None = Field(default=None, min_length=2, max_length=300)
    content: str | None = Field(default=None, min_length=10, max_length=200_000)
    kind: Literal["policy", "faq", "doc"] = "faq"


class RejectBody(BaseModel):
    note: str | None = Field(default=None, max_length=1000)


async def _decide(p: Principal, did: uuid.UUID, action: str, **how) -> dict:
    async with tenant_tx(p.tenant_id) as conn:
        d = await drafts.decide(conn, p.tenant_id, did, p.label, **how)
        if d is None:
            raise HTTPException(409, "this draft does not exist or was already decided")
        await audit(conn, p, f"knowledge.draft_{action}", f"draft:{did}", {"source_id": d["source_id"] and str(d["source_id"])})
    return d


@router.post("/knowledge/drafts/{did}/approve")
async def draft_approve(did: uuid.UUID, body: ApproveBody, p: Principal = Depends(builder)):
    """Publish the draft, as it is or edited, as a source the agent may use."""
    return await _decide(p, did, "approve", approve=body.model_dump())


@router.post("/knowledge/drafts/{did}/reject")
async def draft_reject(did: uuid.UUID, body: RejectBody, p: Principal = Depends(builder)):
    return await _decide(p, did, "reject", note=body.note)


# ------------------------------------------------------------------- sources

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
    title: str = Field(min_length=2, max_length=300)
    content: str = Field(min_length=10, max_length=200_000)
    owner: str = Field(min_length=2, max_length=200)
    kind: str = Field(default="policy", pattern="^(policy|faq|doc)$")
    url: str | None = None
    review_interval_days: int = Field(default=90, ge=1, le=3650)
    note: str | None = Field(default=None, max_length=500)  # why it changed


class EditBody(SourceBody):
    base_version: int | None = None  # the version this edit started from; refused if someone was faster


@router.post("/knowledge")
async def knowledge_create(body: SourceBody, p: Principal = Depends(builder)):
    async with tenant_tx(p.tenant_id) as conn:
        s = await upsert_source(conn, p.tenant_id, by=p.label, **body.model_dump())
        await audit(conn, p, "knowledge.create", f"source:{s['id']}", {"title": body.title})
    return s


@router.put("/knowledge/{sid}")
async def knowledge_update(sid: uuid.UUID, body: EditBody, p: Principal = Depends(builder)):
    async with tenant_tx(p.tenant_id) as conn:
        now = await fetch_one(conn, "select version from knowledge_sources where id=%s for update", (sid,))
        if now is None:
            raise HTTPException(404, "source not found")
        if body.base_version not in (None, now["version"]):
            raise HTTPException(409, f"this source changed while you were editing; it is now at version {now['version']}")
        s = await upsert_source(conn, p.tenant_id, source_id=sid, by=p.label, **body.model_dump(exclude={"base_version"}))
        await audit(conn, p, "knowledge.update", f"source:{sid}", {"title": body.title})
    return s


@router.get("/knowledge/{sid}/versions")
async def knowledge_versions(sid: uuid.UUID, p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        return {"items": await store.versions(conn, sid)}


@router.get("/knowledge/{sid}/versions/{version}")
async def knowledge_version(sid: uuid.UUID, version: int, p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        v = await store.version(conn, sid, version)
    if v is None:
        raise HTTPException(404, "version not found")
    return v


class RollbackBody(BaseModel):
    version: int


@router.post("/knowledge/{sid}/rollback")
async def knowledge_rollback(sid: uuid.UUID, body: RollbackBody, p: Principal = Depends(builder)):
    async with tenant_tx(p.tenant_id) as conn:
        s = await store.rollback(conn, p.tenant_id, sid, body.version, p.label)
        if s is None:
            raise HTTPException(404, "version not found")
        await audit(conn, p, "knowledge.rollback", f"source:{sid}", {"to": body.version, "version": s["version"]})
    return s


@router.post("/knowledge/{sid}/review")
async def knowledge_review(sid: uuid.UUID, p: Principal = Depends(builder)):
    async with tenant_tx(p.tenant_id) as conn:
        if not (await conn.execute("update knowledge_sources set reviewed_at=now() where id=%s", (sid,))).rowcount:
            raise HTTPException(404, "source not found")
        await audit(conn, p, "knowledge.review", f"source:{sid}")
    return {"ok": True}


@router.delete("/knowledge/{sid}")
async def knowledge_delete(sid: uuid.UUID, p: Principal = Depends(builder)):
    async with tenant_tx(p.tenant_id) as conn:
        s = await fetch_one(conn, "delete from knowledge_sources where id=%s returning title", (sid,))
        if s is None:
            raise HTTPException(404, "source not found")
        await audit(conn, p, "knowledge.delete", f"source:{sid}", {"title": s["title"]})
    return {"ok": True}
