"""Overview and insights (F13)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from cairn.api.deps import Principal, viewer
from cairn.db.core import fetch_all, fetch_one, tenant_tx
from cairn.insights.queries import live
from cairn.insights.queries import run as run_insights

router = APIRouter()
LIVE_NAMES = {"active": "active_conversations", "today": "conversations_today", "approvals": "waiting_approvals",
              "stale_sources": "stale_sources", "pending_outcomes": "pending_outcomes",
              "alerts": "open_alerts", "reviews": "reviews_to_do"}

@router.get("/overview")
async def overview(days: int = Query(30, ge=1, le=3650), p: Principal = Depends(viewer)):
    ins = await run_insights(p.tenant_id, days)
    now = await live(p.tenant_id)
    async with tenant_tx(p.tenant_id) as conn:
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
    counts = {short: now[key]["rows"][0]["n"] for short, key in LIVE_NAMES.items()}
    return {"days": days, "metrics": ins["metrics"], "live": counts, "live_metrics": now, "last_eval": last_eval, "recent": recent, "config": cfg}


@router.get("/insights")
async def insights(days: int = Query(30, ge=1, le=3650), p: Principal = Depends(viewer)):
    return await run_insights(p.tenant_id, days)
