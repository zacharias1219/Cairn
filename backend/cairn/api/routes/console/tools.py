"""Tools, risk tiers and credentials (F5)."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from cairn.api.deps import Principal, admin, audit, builder, viewer
from cairn.db.core import fetch_all, tenant_tx
from cairn.security.crypto import seal

router = APIRouter()

@router.get("/tools")
async def tools_list(p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        rows = await fetch_all(conn, """
            select t.id, t.name, t.title, t.description, t.integration, t.server_url, t.input_schema, t.output_schema,
              t.risk_tier, t.requires_approval, t.is_write, t.pap_exposed, t.enabled, t.created_at,
              (t.credential_ciphertext is not null) as has_credential,
              (select count(*) from tool_calls c join conversations v on v.id = c.conversation_id
               where c.tool_name=t.name and not v.is_test) as calls,
              (select count(*) from tool_calls c join conversations v on v.id = c.conversation_id
               where c.tool_name=t.name and c.status='succeeded' and not v.is_test) as succeeded,
              (select round(avg(c.latency_ms)) from tool_calls c join conversations v on v.id = c.conversation_id
               where c.tool_name=t.name and c.latency_ms is not null and not v.is_test) as avg_latency_ms
            from tools t order by t.is_write, t.name""")
        recent = await fetch_all(conn, """
            select tc.id, tc.tool_name, tc.status, tc.risk_tier, tc.approver_label, tc.latency_ms, tc.created_at,
              tc.conversation_id from tool_calls tc left join conversations c on c.id = tc.conversation_id
            where not coalesce(c.is_test, false) order by tc.created_at desc limit 25""")
    return {"items": rows, "recent": recent}


class ToolPatch(BaseModel):
    risk_tier: str | None = Field(default=None, pattern="^(low|medium|high)$")
    requires_approval: bool | None = None
    enabled: bool | None = None
    pap_exposed: bool | None = None


@router.patch("/tools/{name}")
async def tool_patch(name: str, body: ToolPatch, p: Principal = Depends(builder)):
    changes = body.model_dump(exclude_none=True)
    if not changes:
        return {"ok": True}
    sets = ", ".join(f"{k}=%s" for k in changes)
    async with tenant_tx(p.tenant_id) as conn:
        await conn.execute(f"update tools set {sets} where name=%s", (*changes.values(), name))
        await audit(conn, p, "tool.update", f"tool:{name}", changes)
    return {"ok": True}


class Credential(BaseModel):
    secret: str = Field(min_length=4)


@router.put("/tools/{name}/credential")
async def tool_credential(name: str, body: Credential, p: Principal = Depends(admin)):
    ct, wrapped = seal(body.secret.encode(), p.tenant_id)
    async with tenant_tx(p.tenant_id) as conn:
        await conn.execute("update tools set credential_ciphertext=%s, credential_wrapped_key=%s where name=%s",
                           (ct, wrapped, name))
        await audit(conn, p, "tool.credential_set", f"tool:{name}")
    return {"ok": True}
