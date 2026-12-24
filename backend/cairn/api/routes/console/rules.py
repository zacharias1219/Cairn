"""Rules: draft, test, publish (F4, F11)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from cairn.api.deps import Principal, admin, audit, builder, viewer
from cairn.db.core import Jsonb, fetch_all, fetch_one, tenant_tx
from cairn.engine.config import load_config
from cairn.evals.harness import run_suite
from cairn.rules import jsonlogic
from cairn.rules.engine import Rule, evaluate, run_fixtures

router = APIRouter()

@router.get("/rules")
async def rules_list(p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        rows = await fetch_all(conn, """
            select distinct on (rule_key) r.*, (select max(version) from rules x where x.rule_key=r.rule_key
              and x.status='published') as published_version,
              (select count(*) from rule_decisions d join conversations c on c.id = d.conversation_id
               where d.rule_key=r.rule_key and d.outcome<>'allow' and not c.is_test
               and d.created_at > now() - interval '30 days') as firings_30d
            from rules r order by rule_key, version desc""")
    for r in rows:
        r["variables"] = jsonlogic.variables(r["condition"])
    return {"items": rows}


@router.get("/rules/{key}")
async def rule_get(key: str, p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        versions = await fetch_all(conn, "select * from rules where rule_key=%s order by version desc", (key,))
        recent = await fetch_all(conn, """
            select d.conversation_id, d.turn_id, d.outcome, d.message, d.tool, d.context, d.created_at
            from rule_decisions d join conversations c on c.id = d.conversation_id
            where d.rule_key=%s and d.outcome<>'allow' and not c.is_test
            order by d.created_at desc limit 20""", (key,))
    if not versions:
        raise HTTPException(404, "rule not found")
    return {"versions": versions, "recent_firings": recent}


class RuleBody(BaseModel):
    rule_key: str = Field(pattern=r"^[a-z0-9_]{3,60}$")
    name: str
    description: str = ""
    event: str = Field(pattern="^(tool_call|reply)$")
    tool: str | None = None
    condition: Any
    outcome: str = Field(pattern="^(allow|warn|block|require_approval)$")
    message: str = ""
    severity: str = "high"
    fixtures: list[dict] = []


@router.post("/rules")
async def rule_save_draft(body: RuleBody, p: Principal = Depends(builder)):
    try:
        jsonlogic.validate(body.condition)
    except jsonlogic.RuleSyntaxError as e:
        raise HTTPException(422, str(e)) from e
    async with tenant_tx(p.tenant_id) as conn:
        cur = await fetch_one(conn, "select id, version, status from rules where rule_key=%s order by version desc "
                                    "limit 1", (body.rule_key,))
        if cur and cur["status"] == "draft":
            await conn.execute("""
                update rules set name=%s, description=%s, event=%s, tool=%s, condition=%s, outcome=%s, message=%s,
                  severity=%s, fixtures=%s, created_by=%s where id=%s""",
                (body.name, body.description, body.event, body.tool, Jsonb(body.condition), body.outcome, body.message,
                 body.severity, Jsonb(body.fixtures), p.user_id, cur["id"]))
            v = cur["version"]
        else:
            v = (cur["version"] + 1) if cur else 1
            await conn.execute("""
                insert into rules (tenant_id, rule_key, version, status, name, description, event, tool, condition,
                  outcome, message, severity, fixtures, created_by)
                values (%s,%s,%s,'draft',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (p.tenant_id, body.rule_key, v, body.name, body.description, body.event, body.tool,
                 Jsonb(body.condition), body.outcome, body.message, body.severity, Jsonb(body.fixtures), p.user_id))
        await audit(conn, p, "rule.save_draft", f"rule:{body.rule_key}@v{v}")
    rule = Rule(body.rule_key, v, body.name, body.event, body.condition, body.outcome, body.message, body.tool,
                body.severity, body.fixtures)
    return {"version": v, "fixture_failures": run_fixtures(rule)}


class RuleTest(BaseModel):
    context: dict[str, Any]


@router.post("/rules/{key}/test")
async def rule_test(key: str, body: RuleTest, p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        r = await fetch_one(conn, "select * from rules where rule_key=%s order by version desc limit 1", (key,))
    if r is None:
        raise HTTPException(404, "rule not found")
    rule = Rule.from_row(r)
    d = evaluate([rule], rule.event, body.context, tool=body.context.get("tool") or rule.tool)
    return {"fires": bool(d.firings), "outcome": d.outcome, "decision": d.as_dict(),
            "fixture_failures": run_fixtures(rule)}


@router.post("/rules/{key}/publish")
async def rule_publish(key: str, p: Principal = Depends(builder)):
    async with tenant_tx(p.tenant_id) as conn:
        r = await fetch_one(conn, "select * from rules where rule_key=%s and status='draft' "
                                  "order by version desc limit 1", (key,))
        active = await fetch_all(conn, "select distinct on (rule_key) * from rules where status='published' "
                                       "order by rule_key, version desc")
    if r is None:
        raise HTTPException(409, "no draft version of this rule")
    rule = Rule.from_row(r)
    failures = run_fixtures(rule)
    if failures:
        async with tenant_tx(p.tenant_id) as conn:
            await audit(conn, p, "rule.publish_refused", f"rule:{key}@v{r['version']}", {"fixtures": failures})
        raise HTTPException(409, {"message": "Publishing refused: a fixture failed", "fixture_failures": failures})
    # The release gate runs with the candidate rule set before anything goes live.
    candidate = [a for a in active if a["rule_key"] != key] + [r]
    async with tenant_tx(p.tenant_id) as conn:
        cfg, v = await load_config(conn)
    cfg = {**cfg, "rules_override": candidate}
    report = await run_suite(p.tenant_id, config=cfg, version=v, trigger=f"publish rule {key}@v{r['version']}",
                             suites=["critical", "adversarial", "scenario"], include_judge=False)
    async with tenant_tx(p.tenant_id) as conn:
        if not report["passed"]:
            await audit(conn, p, "rule.publish_refused", f"rule:{key}@v{r['version']}", {"run_id": report["run_id"]})
            raise HTTPException(409, {"message": "Publishing refused: a release gate failed", "report": report})
        await conn.execute("update rules set status='published', published_by=%s, published_at=now() where id=%s",
                           (p.user_id, r["id"]))
        await audit(conn, p, "rule.publish", f"rule:{key}@v{r['version']}", {"run_id": report["run_id"]})
    return {"published": r["version"], "report": report}


class Toggle(BaseModel):
    enabled: bool


@router.post("/rules/{key}/toggle")
async def rule_toggle(key: str, body: Toggle, p: Principal = Depends(admin)):
    async with tenant_tx(p.tenant_id) as conn:
        await conn.execute("update rules set enabled=%s where rule_key=%s", (body.enabled, key))
        await audit(conn, p, "rule.enable" if body.enabled else "rule.disable", f"rule:{key}")
    return {"ok": True}
