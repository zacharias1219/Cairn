"""Agent configuration: draft, diff, publish, rollback (F11)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from cairn.api.deps import Principal, audit, builder, viewer
from cairn.db.core import Jsonb, fetch_all, fetch_one, tenant_tx
from cairn.engine.config import DEFAULT_CONFIG, load_config, merged
from cairn.evals.harness import run_suite

router = APIRouter()

@router.get("/config")
async def config_get(p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        versions = await fetch_all(conn, """
            select a.version, a.status, a.note, a.created_at, a.published_at, a.eval_run_id,
              cu.name as created_by, pu.name as published_by
            from agent_configs a left join users cu on cu.id=a.created_by left join users pu on pu.id=a.published_by
            order by a.version desc""")
        published, pv = await load_config(conn)
        draft, dv = await load_config(conn, draft=True)
    return {"published": {"version": pv, "config": published}, "draft": {"version": dv, "config": draft},
            "versions": versions, "defaults": DEFAULT_CONFIG}


@router.get("/config/versions/{version}")
async def config_version(version: int, p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        row = await fetch_one(conn, "select * from agent_configs where version=%s", (version,))
    if row is None:
        raise HTTPException(404, "version not found")
    row["config"] = merged(row["config"])
    return row


class DraftBody(BaseModel):
    config: dict[str, Any]
    note: str | None = None


@router.put("/config/draft")
async def config_save_draft(body: DraftBody, p: Principal = Depends(builder)):
    cfg = merged(body.config)
    async with tenant_tx(p.tenant_id) as conn:
        draft = await fetch_one(conn, "select id, version from agent_configs where status='draft' "
                                      "order by version desc limit 1")
        if draft:
            await conn.execute("update agent_configs set config=%s, note=%s, created_by=%s where id=%s",
                               (Jsonb(cfg), body.note, p.user_id, draft["id"]))
            v = draft["version"]
        else:
            v = (await fetch_one(conn, "select coalesce(max(version),0)+1 as v from agent_configs"))["v"]
            await conn.execute("insert into agent_configs (tenant_id, version, status, config, note, created_by) "
                               "values (%s,%s,'draft',%s,%s,%s)", (p.tenant_id, v, Jsonb(cfg), body.note, p.user_id))
        await audit(conn, p, "config.save_draft", f"config:v{v}", {"note": body.note})
    return {"version": v}


class PublishBody(BaseModel):
    cost_signoff: str | None = None


async def _gate(p: Principal, config: dict, version: int, trigger: str, cost_signoff: str | None) -> dict:
    return await run_suite(p.tenant_id, config=config, version=version, trigger=trigger, cost_signoff=cost_signoff)


@router.post("/config/publish")
async def config_publish(body: PublishBody, p: Principal = Depends(builder)):
    async with tenant_tx(p.tenant_id) as conn:
        draft = await fetch_one(conn, "select * from agent_configs where status='draft' order by version desc limit 1")
    if draft is None:
        raise HTTPException(409, "there is no draft to publish")
    report = await _gate(p, merged(draft["config"]), draft["version"], f"publish config v{draft['version']}",
                         body.cost_signoff)
    async with tenant_tx(p.tenant_id) as conn:
        await conn.execute("update agent_configs set eval_run_id=%s where id=%s", (report["run_id"], draft["id"]))
        if not report["passed"]:
            await audit(conn, p, "config.publish_refused", f"config:v{draft['version']}",
                        {"run_id": report["run_id"], "gates": [g for g in report["gates"] if not g["passed"]]})
            raise HTTPException(409, {"message": "Publishing refused: a release gate failed", "report": report})
        await conn.execute("update agent_configs set status='archived' where status='published'")
        await conn.execute("update agent_configs set status='published', published_by=%s, published_at=now() "
                           "where id=%s", (p.user_id, draft["id"]))
        await audit(conn, p, "config.publish", f"config:v{draft['version']}",
                    {"run_id": report["run_id"], "signoff": body.cost_signoff})
    return {"published": draft["version"], "report": report}


class Rollback(BaseModel):
    version: int


@router.post("/config/rollback")
async def config_rollback(body: Rollback, p: Principal = Depends(builder)):
    async with tenant_tx(p.tenant_id) as conn:
        target = await fetch_one(conn, "select * from agent_configs where version=%s", (body.version,))
        if target is None:
            raise HTTPException(404, "version not found")
        v = (await fetch_one(conn, "select coalesce(max(version),0)+1 as v from agent_configs"))["v"]
        await conn.execute("update agent_configs set status='archived' where status in ('published','draft')")
        await conn.execute("""
            insert into agent_configs (tenant_id, version, status, config, note, created_by, published_by, published_at)
            values (%s,%s,'published',%s,%s,%s,%s,now())""",
            (p.tenant_id, v, Jsonb(target["config"]), f"Rollback to v{body.version}", p.user_id, p.user_id))
        await audit(conn, p, "config.rollback", f"config:v{body.version}", {"new_version": v})
    return {"published": v, "restored_from": body.version}
