"""Prices, the spending cap and the monthly statement (section 13).

A resolution belongs to the calendar month (UTC) in which its outcome was
finalized. The cap and the statement both go by that month, so a closed
month never changes. Amounts are Decimal from the database to the response.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from decimal import Decimal

from psycopg import AsyncConnection

from cairn.db.core import fetch_all, fetch_one
from cairn.outcomes.issues import IN_SCOPE

WORKFLOWS = IN_SCOPE - {"complaint"}  # a complaint belongs to the workflow it is about


@dataclass(frozen=True)
class Plan:
    name: str
    platform_fee_usd: Decimal | None    # None: agreed with each company
    per_resolution_usd: Decimal | None
    includes: str
    workflows: int | None = None        # None: no limit
    channels: int | None = None
    integrations: int | None = None
    days: int | None = None


# The one place prices are written down.
RATE_CARD: dict[str, Plan] = {
    "pilot": Plan("Pilot", Decimal("1000"), Decimal("1.25"), "One workflow, one channel, one integration",
                  workflows=1, channels=1, integrations=1, days=90),
    "growth": Plan("Growth", Decimal("2000"), Decimal("1.00"),
                   "Up to five workflows, chat and email, PAP gateway, three integrations",
                   workflows=5, channels=3, integrations=3),
    "scale": Plan("Scale", None, None, "SSO, data residency, support commitments"),
}


@dataclass(frozen=True)
class Terms:
    plan: str
    rate: Decimal | None
    fee: Decimal | None
    cap: Decimal | None     # None: no cap; zero: charge for nothing


def terms(tenant: dict) -> Terms:
    """What this company pays. A negotiated rate or fee is kept in its settings (``cairn tenant plan``)."""
    s, card = tenant["settings"] or {}, RATE_CARD[tenant["plan"]]

    def money(key: str) -> Decimal | None:
        return None if s.get(key) is None else Decimal(str(s[key]))
    return Terms(tenant["plan"], card.per_resolution_usd or money("resolution_rate_usd"),
                 card.platform_fee_usd or money("platform_fee_usd"), money("monthly_cap_usd"))


def month_of(at: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    """The start of the billing month that ``at`` falls in, and of the next one."""
    start = at.astimezone(dt.UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start, (start + dt.timedelta(days=32)).replace(day=1)


async def spent(conn: AsyncConnection, at: dt.datetime) -> Decimal:
    row = await fetch_one(conn, "select coalesce(sum(amount_usd),0) as s from outcomes where status='final' "
                                "and not is_test and finalized_at >= %s and finalized_at < %s", month_of(at))
    return row["s"]


def _allowance(name: str, included: int | None, in_use: list[str]) -> dict:
    return {"name": name, "included": included, "used": len(in_use), "in_use": in_use,
            "over": included is not None and len(in_use) > included}


async def statement(conn: AsyncConnection, tenant_id: uuid.UUID, month: dt.date | None = None) -> dict:
    now = dt.datetime.now(dt.UTC)
    start, end = month_of(dt.datetime(month.year, month.month, 1, tzinfo=dt.UTC) if month else now)
    t = await fetch_one(conn, "select plan, settings, created_at from tenants where id=%s", (tenant_id,))
    tm, card = terms(t), RATE_CARD[t["plan"]]
    period = {"from": start, "to": end}
    totals = await fetch_one(conn, """
        select count(*) filter (where billable) as billable, coalesce(sum(amount_usd),0) as usage_usd,
          count(*) filter (where verified) as verified, count(*) filter (where not billable) as free
        from outcomes where not is_test and status='final' and finalized_at >= %(from)s and finalized_at < %(to)s""", period)
    totals["pending"] = (await fetch_one(conn, "select count(*) as n from outcomes where not is_test "
                                               "and status='pending'"))["n"]
    reasons = await fetch_all(conn, """
        select coalesce(nonbillable_reason, 'billable') as reason, count(*) as n from outcomes
        where not is_test and status='final' and finalized_at >= %(from)s and finalized_at < %(to)s
        group by 1 order by n desc, 1""", period)
    workflows = await fetch_all(conn, """
        select distinct t.intent from turns t join conversations c on c.id=t.conversation_id
        where not c.is_test and t.intent = any(%(w)s) and t.started_at >= %(from)s and t.started_at < %(to)s order by 1""",
        {**period, "w": sorted(WORKFLOWS)})
    channels = await fetch_all(conn, "select distinct channel from conversations where not is_test and "
                                     "started_at >= %(from)s and started_at < %(to)s order by 1", period)
    integrations = await fetch_all(conn, "select distinct integration from tools where enabled order by 1")
    pilot_ends = t["created_at"] + dt.timedelta(days=card.days) if card.days else None
    return {
        "plan": tm.plan, "platform_fee_usd": tm.fee, "rate_per_resolution_usd": tm.rate, "monthly_cap_usd": tm.cap,
        "period": {"month": start.date().isoformat()[:7], "from": start, "to": end,
                   "counted_by": "the month an outcome is finalized in, UTC"},
        "month": totals, "nonbillable_reasons": reasons,
        "estimated_invoice_usd": None if tm.fee is None else tm.fee + totals["usage_usd"],
        # Reported, never enforced: going over a plan must not leave a customer without an answer.
        "allowances": [_allowance("workflows", card.workflows, [r["intent"] for r in workflows]),
                       _allowance("channels", card.channels, [r["channel"] for r in channels]),
                       _allowance("integrations", card.integrations, [r["integration"] for r in integrations])],
        "pilot": {"days": card.days, "ends_at": pilot_ends, "over": now > pilot_ends} if pilot_ends else None,
        "rate_card": [{"plan": key, "name": p.name, "platform_fee_usd": p.platform_fee_usd,
                       "per_resolution_usd": p.per_resolution_usd, "days": p.days, "workflows": p.workflows,
                       "channels": p.channels, "integrations": p.integrations, "includes": p.includes}
                      for key, p in RATE_CARD.items()],
    }
