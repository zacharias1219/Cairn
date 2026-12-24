"""Overview and insights (F13)."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from cairn.api.deps import Principal, viewer
from cairn.db.core import fetch_all, fetch_one, tenant_tx
from cairn.insights.queries import run as run_insights

router = APIRouter()

@router.get("/overview")
async def overview(days: int = 30, p: Principal = Depends(viewer)):
    ins = await run_insights(p.tenant_id, days)
    m = ins["metrics"]
    async with tenant_tx(p.tenant_id) as conn:
        live = await fetch_one(conn, """
            select
              (select count(*) from conversations where not is_test and ended_at is null) as active,
              (select count(*) from conversations where not is_test and started_at >= now() - interval '24 hours') as today,
              (select count(*) from tool_calls tc left join conversations c on c.id = tc.conversation_id
               where tc.status='pending_approval' and not coalesce(c.is_test, false)) as approvals,
              (select count(*) from knowledge_sources where reviewed_at + make_interval(days => review_interval_days) < now()) as stale_sources,
              (select count(*) from outcomes where status='pending' and not is_test) as pending_outcomes""")
        last_eval = await fetch_one(conn, "select id, status, summary, gates, finished_at, config_version from eval_runs "
                                          "where status <> 'running' order by started_at desc limit 1")
        recent = await fetch_all(conn, """
            select c.id, c.channel, c.status, c.intent, c.started_at, c.last_activity_at, cu.display_name, cu.email,
              (select content from messages m where m.conversation_id=c.id and m.role in ('customer','outside_agent')
               order by created_at limit 1) as first_message,
              (select final_verdict from turns t where t.conversation_id=c.id order by seq desc limit 1) as last_verdict,
              o.type as outcome, o.billable
            from conversations c left join customers cu on cu.id=c.customer_id
            left join outcomes o on o.conversation_id=c.id
            where not c.is_test order by c.last_activity_at desc limit 8""")
        cfg = await fetch_one(conn, "select version, published_at from agent_configs where status='published' "
                                    "order by published_at desc nulls last limit 1")
    return {"days": days, "metrics": m, "live": live, "last_eval": last_eval, "recent": recent, "config": cfg}


@router.get("/insights")
async def insights(days: int = 30, p: Principal = Depends(viewer)):
    return await run_insights(p.tenant_id, days)
