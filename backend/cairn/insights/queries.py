"""Insights (F13).

Every dashboard number is produced by exactly the query shown next to it
in the console, run against the raw tables. ``reproduce`` is that query with
the company and the date filled in, ready to paste into psql. Counts are never
precomputed; only which contact reason a conversation belongs to is stored
(``conversation_topics``, see ``insights.reasons``). Test and evaluation
conversations are always excluded.
"""

from __future__ import annotations

import datetime as dt
import uuid

from cairn.db.core import fetch_all, tenant_tx

_REASONS = """select coalesce(r.label, 'Other') as reason, count(*) as conversations,
       count(*) filter (where o.type <> 'resolved' or (o.status = 'final' and not o.verified)) as poor_outcomes,
       round(100.0 * count(*) filter (where o.type <> 'resolved' or (o.status = 'final' and not o.verified))
             / nullif(count(o.id), 0), 1) as poor_outcome_pct
from conversation_topics t join conversations c on c.id = t.conversation_id
left join contact_reasons r on r.id = t.reason_id left join outcomes o on o.conversation_id = c.id
where not c.is_test and c.started_at >= %(since)s
group by 1
"""

QUERIES: dict[str, dict[str, str]] = {
    "verified_resolution_rate": {
        "title": "Verified resolution rate",
        "description": "Finalized outcomes that were verified as solved, over all finalized outcomes of conversations "
                       "about something the agent is meant to solve (orders, refunds, addresses, memberships, policy "
                       "and complaints).",
        "sql": """select count(*) filter (where verified) as resolved,
       count(*) as finalized,
       round(100.0 * count(*) filter (where verified) / nullif(count(*), 0), 1) as rate_pct
from outcomes
where status = 'final' and in_scope and not is_test and ended_at >= %(since)s""",
    },
    "outcome_mix": {
        "title": "Outcome mix",
        "description": "How conversations ended, including outcomes still inside their re-contact window.",
        "sql": """select type, status, count(*) as n
from outcomes
where not is_test and ended_at >= %(since)s
group by type, status
order by n desc""",
    },
    "escalation_reasons": {
        "title": "Escalations by reason",
        "description": "Handoffs to the help desk, grouped by the reason code the orchestrator recorded.",
        "sql": """select h.reason_code, count(*) as n
from handoffs h join conversations c on c.id = h.conversation_id
where not c.is_test and h.created_at >= %(since)s
group by h.reason_code
order by n desc""",
    },
    "escalation_rate": {
        "title": "Escalation rate",
        "description": "Conversations that ended in a handoff, over all conversations started.",
        "sql": """select count(*) filter (where exists (select 1 from handoffs h where h.conversation_id = c.id)) as escalated,
       count(*) as conversations,
       round(100.0 * count(*) filter (where exists (select 1 from handoffs h where h.conversation_id = c.id))
             / nullif(count(*), 0), 1) as rate_pct
from conversations c
where not c.is_test and c.started_at >= %(since)s""",
    },
    "cost_per_resolution": {
        "title": "Model cost per verified resolution",
        "description": "Model spend on all conversations in the period, over verified resolutions.",
        "sql": """select round(sum(t.cost_usd)::numeric, 4) as model_cost_usd,
       (select count(*) from outcomes o where o.verified and not o.is_test and o.ended_at >= %(since)s) as resolutions,
       round(sum(t.cost_usd)::numeric / nullif((select count(*) from outcomes o
             where o.verified and not o.is_test and o.ended_at >= %(since)s), 0), 4) as cost_per_resolution_usd
from turns t join conversations c on c.id = t.conversation_id
where not c.is_test and t.started_at >= %(since)s""",
    },
    "supervisor_interventions": {
        "title": "Supervisor interventions by type",
        "description": "Every non-approve verdict, grouped by verdict and reason code.",
        "sql": """select v.verdict, v.reason_code, count(*) as n
from supervisor_verdicts v join conversations c on c.id = v.conversation_id
where not c.is_test and v.verdict <> 'approve' and v.created_at >= %(since)s
group by v.verdict, v.reason_code
order by n desc""",
    },
    "contact_reasons": {
        "title": "Top contact reasons",
        "description": "Closed conversations grouped by what they were about, largest first, with the share that ended "
                       "poorly (escalated, abandoned, failed, or finalized without being verified). 'Other' holds "
                       "subjects that fewer than three people raised.",
        "sql": _REASONS + "order by conversations desc, reason",
    },
    "contact_reasons_by_poor_outcome": {
        "title": "Contact reasons that go wrong most",
        "description": "The same groups, worst first. Groups under three conversations are left out.",
        "sql": _REASONS + "having count(*) >= 3\norder by poor_outcome_pct desc nulls last, conversations desc, reason",
    },
    "contacts_by_intent": {
        "title": "Conversations by kind of request",
        "description": "Conversations by the last thing the customer asked for, ranked by volume.",
        "sql": """select coalesce(c.intent, 'unclassified') as intent, count(*) as conversations
from conversations c
where not c.is_test and c.started_at >= %(since)s
group by 1
order by conversations desc, intent""",
    },
    "csat": {
        "title": "Customer satisfaction",
        "description": "Average CSAT (1-5) where the tenant collects it.",
        "sql": """select round(avg(s.value)::numeric, 2) as avg_csat, count(*) as responses
from customer_signals s join conversations c on c.id = s.conversation_id
where s.kind = 'csat' and not c.is_test and s.created_at >= %(since)s""",
    },
    "daily_volume": {
        "title": "Daily conversations and resolutions",
        "description": "Conversations started per day, and how many became verified resolutions.",
        "sql": """select date_trunc('day', c.started_at)::date as day,
       count(*) as conversations,
       count(*) filter (where o.verified) as verified_resolutions,
       count(*) filter (where o.type = 'escalated') as escalated
from conversations c left join outcomes o on o.conversation_id = c.id
where not c.is_test and c.started_at >= %(since)s
group by 1
order by 1""",
    },
    "latency": {
        "title": "Reply latency",
        "description": "Turn latency from customer message to approved reply, supervisor included.",
        "sql": """select percentile_disc(0.5) within group (order by t.latency_ms) as p50_ms,
       percentile_disc(0.95) within group (order by t.latency_ms) as p95_ms,
       count(*) as turns
from turns t join conversations c on c.id = t.conversation_id
where not c.is_test and t.latency_ms is not null and t.started_at >= %(since)s""",
    },
    "rule_firings": {
        "title": "Rule firings",
        "description": "How often each rule changed the outcome of an action or reply.",
        "sql": """select d.rule_key, d.outcome, count(*) as n
from rule_decisions d join conversations c on c.id = d.conversation_id
where not c.is_test and d.outcome <> 'allow' and d.created_at >= %(since)s
group by d.rule_key, d.outcome
order by n desc""",
    },
}


# What is going on right now, whatever period the page shows.
LIVE: dict[str, dict[str, str]] = {
    "active_conversations": {
        "title": "Open conversations", "description": "Conversations that have not ended.",
        "sql": "select count(*) as n from conversations where not is_test and ended_at is null"},
    "conversations_today": {
        "title": "Last 24 hours", "description": "Conversations started in the last 24 hours.",
        "sql": "select count(*) as n from conversations where not is_test and started_at >= now() - interval '24 hours'"},
    "waiting_approvals": {
        "title": "Waiting for approval", "description": "Actions that need a person's decision.",
        "sql": """select count(*) as n from tool_calls t left join conversations c on c.id = t.conversation_id
where t.status = 'pending_approval' and not coalesce(c.is_test, false)"""},
    "stale_sources": {
        "title": "Stale sources", "description": "Knowledge sources past their review date.",
        "sql": """select count(*) as n from knowledge_sources
where reviewed_at + make_interval(days => review_interval_days) < now()"""},
    "pending_outcomes": {
        "title": "Pending outcomes", "description": "Outcomes still inside their re-contact window.",
        "sql": "select count(*) as n from outcomes where status = 'pending' and not is_test"},
    "open_alerts": {
        "title": "Open alerts", "description": "Alerts nobody has acknowledged.",
        "sql": "select count(*) as n from alerts where acknowledged_at is null"},
    "reviews_to_do": {
        "title": "Conversations to review", "description": "Conversations drawn for the latest weekly review and not read.",
        "sql": """select count(*) as n from review_samples
where reviewed_at is null and conversation_id is not null and week = (select max(week) from review_samples)"""},
}


async def _measure(tenant_id: uuid.UUID, queries: dict[str, dict[str, str]], since: dt.datetime) -> dict:
    out = {}
    async with tenant_tx(tenant_id) as conn:
        for key, q in queries.items():
            text = q["sql"].replace("%(since)s", f"'{since.isoformat()}'::timestamptz")
            out[key] = {**q, "rows": await fetch_all(conn, text),
                        "reproduce": f"begin;\nselect set_config('app.tenant_id', '{uuid.UUID(str(tenant_id))}', true);\n{text}"}
    return out


async def run(tenant_id: uuid.UUID, days: int = 30, keys: list[str] | None = None) -> dict:
    since = dt.datetime.now(dt.UTC) - dt.timedelta(days=days)
    chosen = {k: q for k, q in QUERIES.items() if not keys or k in keys}
    return {"since": since, "days": days, "metrics": await _measure(tenant_id, chosen, since)}


async def live(tenant_id: uuid.UUID) -> dict:
    return await _measure(tenant_id, LIVE, dt.datetime.now(dt.UTC))
