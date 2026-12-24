"""Evaluation runs and cases (F12)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from cairn.api.deps import Principal, audit, builder, viewer
from cairn.db.core import Jsonb, fetch_all, fetch_one, tenant_tx
from cairn.engine.config import load_config
from cairn.evals.harness import run_suite

router = APIRouter()

@router.get("/evals/runs")
async def eval_runs(p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        return {"items": await fetch_all(conn, "select * from eval_runs order by started_at desc limit 50")}


@router.get("/evals/runs/{rid}")
async def eval_run(rid: uuid.UUID, p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        run = await fetch_one(conn, "select * from eval_runs where id=%s", (rid,))
        if run is None:
            raise HTTPException(404, "run not found")
        run["results"] = await fetch_all(conn, "select r.*, c.name from eval_results r left join eval_cases c "
                                               "on c.key = r.case_key where r.run_id=%s order by r.passed, r.case_key",
                                         (rid,))
    return run


class EvalRun(BaseModel):
    use_draft: bool = True
    suites: list[str] | None = None


@router.post("/evals/run")
async def eval_start(body: EvalRun, p: Principal = Depends(builder)):
    async with tenant_tx(p.tenant_id) as conn:
        cfg, v = await load_config(conn, draft=body.use_draft)
    report = await run_suite(p.tenant_id, config=cfg, version=v, trigger=f"console ({p.label})", suites=body.suites)
    return report


@router.get("/evals/cases")
async def eval_cases(p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        rows = await fetch_all(conn, "select key, suite, name, category, critical, spec from eval_cases order by key")
    return {"items": rows}


class CaseBody(BaseModel):
    key: str = Field(pattern=r"^custom\.[a-z0-9_.-]{3,80}$")
    name: str
    category: str = "custom"
    critical: bool = False
    customer: dict | None = None
    turns: list[dict]


@router.post("/evals/cases")
async def eval_case_create(body: CaseBody, p: Principal = Depends(builder)):
    spec = {**body.model_dump(), "suite": "critical" if body.critical else "scenario"}
    async with tenant_tx(p.tenant_id) as conn:
        await conn.execute("""
            insert into eval_cases (tenant_id, key, suite, name, category, critical, spec) values (%s,%s,%s,%s,%s,%s,%s)
            on conflict (tenant_id, key) do update set spec=excluded.spec, name=excluded.name""",
            (p.tenant_id, body.key, spec["suite"], body.name, body.category, body.critical, Jsonb(spec)))
        await audit(conn, p, "eval.case_save", f"case:{body.key}")
    return {"ok": True}
