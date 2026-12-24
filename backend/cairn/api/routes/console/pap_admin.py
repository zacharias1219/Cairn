"""Outside agents, as the operator sees them (F8)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from cairn.api.deps import Principal, admin, audit, builder, viewer
from cairn.config import get_settings
from cairn.db.core import fetch_all, fetch_one, tenant_tx
from cairn.pap.gateway import revoke

router = APIRouter()

@router.get("/pap")
async def pap_overview(p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        agents = await fetch_all(conn, """
            select a.*, (select count(*) from pap_actions x where x.agent_identity=a.agent_identity) as actions,
              (select max(created_at) from pap_actions x where x.agent_identity=a.agent_identity) as last_seen
            from pap_agents a order by a.created_at""")
        sessions = await fetch_all(conn, """
            select s.id, s.agent_identity, s.mode, s.scopes, s.consent, s.created_at, s.expires_at, s.revoked_at,
              cu.email from pap_sessions s left join customers cu on cu.id=s.customer_id
            where s.mode <> 'pending_consent' order by s.created_at desc limit 50""")
        actions = await fetch_all(conn, "select * from pap_actions order by created_at desc limit 100")
        slug = (await fetch_one(conn, "select slug from tenants where id=%s", (p.tenant_id,)))["slug"]
    from cairn.pap.gateway import manifest

    return {"agents": agents, "sessions": sessions, "actions": actions,
            "manifest": await manifest(p.tenant_id, slug, get_settings().public_url)}


class AgentBody(BaseModel):
    agent_identity: str = Field(pattern=r"^agent://.+")
    display_name: str
    status: str = Field(default="allow", pattern="^(allow|deny)$")
    rate_limit_per_min: int = Field(default=30, ge=0, le=6000)


@router.post("/pap/agents")
async def pap_agent_upsert(body: AgentBody, p: Principal = Depends(admin)):
    async with tenant_tx(p.tenant_id) as conn:
        await conn.execute("""
            insert into pap_agents (tenant_id, agent_identity, display_name, status, rate_limit_per_min)
            values (%s,%s,%s,%s,%s)
            on conflict (tenant_id, agent_identity) do update set display_name=excluded.display_name,
              status=excluded.status, rate_limit_per_min=excluded.rate_limit_per_min""",
            (p.tenant_id, body.agent_identity, body.display_name, body.status, body.rate_limit_per_min))
        await audit(conn, p, "pap.agent_update", body.agent_identity, body.model_dump())
    return {"ok": True}


@router.post("/pap/sessions/{sid}/revoke")
async def pap_revoke(sid: uuid.UUID, p: Principal = Depends(builder)):
    await revoke(p.tenant_id, sid, p.label)
    async with tenant_tx(p.tenant_id) as conn:
        await audit(conn, p, "pap.revoke", f"pap_session:{sid}")
    return {"ok": True}
