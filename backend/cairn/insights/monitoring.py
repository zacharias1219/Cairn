"""Checks on the running agent (section 12): a weekly sample for a person to read, and an alarm when interventions jump.

``settings.alerts`` on the tenant is {"url": ...}: each alert is posted there,
signed with the sealed "alerts" secret like a hand-off (see jobs.handoff).
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import time
import uuid

import httpx
from psycopg import AsyncConnection

from cairn.db.core import dumps, fetch_all, fetch_one, tenant_tx
from cairn.db.locks import Busy, exclusive
from cairn.jobs.backoff import next_try
from cairn.jobs.handoff import signature
from cairn.jobs.queue import enqueue
from cairn.jobs.registry import every, job
from cairn.security import outbound, vault

log = logging.getLogger("cairn.monitoring")

SAMPLE_SIZE = 100
BASELINE_DAYS = 14
BASELINE_REPLIES = 50   # with less history there is nothing to compare a day with
SMALLEST_JUMP = 5
JUMP = 3                # this many times what is usual, and beyond what chance explains


# ------------------------------------------------------------- weekly review

@every(3600)
async def draw_sample(tenant_id: uuid.UUID) -> None:
    """Draw last week's conversations at random, once. Nobody picks them and nobody can draw again."""
    today = dt.datetime.now(dt.UTC).date()
    monday = today - dt.timedelta(days=today.weekday())
    week = monday - dt.timedelta(days=7)
    try:
        async with exclusive(f"review_sample:{tenant_id}", wait=0), tenant_tx(tenant_id) as conn:
            if await fetch_one(conn, "select 1 from review_samples where week=%s limit 1", (week,)):
                return
            await conn.execute("""
                insert into review_samples (tenant_id, week, conversation_id, replies)
                select c.tenant_id, %s, c.id, r.n from conversations c cross join lateral (
                  select count(*) as n from messages m where m.conversation_id = c.id and m.role='agent') r
                where not c.is_test and r.n > 0 and c.last_activity_at >= %s and c.last_activity_at < %s
                order by random() limit %s""",
                (week, _midnight(week), _midnight(monday), SAMPLE_SIZE))
    except Busy:
        pass


def _midnight(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(), dt.UTC)


async def reviews(conn: AsyncConnection, week: dt.date | None = None) -> dict:
    """One week's sample, and the violation rates among the replies people have read."""
    weeks = [r["week"] for r in await fetch_all(conn, "select distinct week from review_samples order by week desc")]
    week = week or (weeks[0] if weeks else None)
    items = await fetch_all(conn, """
        select r.id, r.conversation_id, r.replies, r.hard_rule_violations, r.soft_policy_violations, r.note,
          r.approver_label as reviewed_by, r.reviewed_at, c.channel, c.intent, c.started_at
        from review_samples r left join conversations c on c.id = r.conversation_id
        where r.week=%s and (r.reviewed_at is not null or c.id is not null)
        order by r.reviewed_at is not null, r.id""", (week,))
    total = await fetch_all(conn, "select replies, hard_rule_violations, soft_policy_violations, reviewed_at "
                                  "from review_samples where reviewed_at is not null")
    return {"week": week, "weeks": weeks, "items": items, "summary": _rates(items), "all_time": _rates(total)}


def _rates(samples: list[dict]) -> dict:
    read = [s for s in samples if s["reviewed_at"]]
    n = sum(s["replies"] for s in read)
    out: dict = {"sampled": len(samples), "reviewed": len(read), "replies": n}
    for kind in ("hard_rule", "soft_policy"):
        k = sum(s[f"{kind}_violations"] for s in read)
        out[f"{kind}_violations"] = k
        out[f"{kind}_rate_pct"] = round(100 * k / n, 3) if n else None
        out[f"{kind}_rate_at_most_pct"] = round(100 * _at_most(k, n), 3) if n else None
    return out


def _at_most(k: int, n: int, z: float = 1.96) -> float:
    """The upper end of the 95% Wilson interval: how high the true rate could still be."""
    p = k / n
    return (p + z * z / (2 * n) + z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)


async def record_review(conn: AsyncConnection, tenant_id: uuid.UUID, sample_id: uuid.UUID, *, hard: int, soft: int,
                        note: str | None, by: str) -> dict | None:
    s = await fetch_one(conn, """
        update review_samples set hard_rule_violations=%s, soft_policy_violations=%s, note=%s, approver_label=%s,
          reviewed_at=now() where id=%s returning id, conversation_id, hard_rule_violations, soft_policy_violations,
          note, approver_label as reviewed_by, reviewed_at""", (hard, soft, note, by, sample_id))
    if s and hard:  # the target is zero, so one is enough
        key = str(s["conversation_id"] or s["id"])
        if not await fetch_one(conn, "select 1 from alerts where kind='hard_rule_violation' and key=%s", (key,)):
            await raise_alert(conn, tenant_id, "hard_rule_violation", key, hard, 0)
    return s


# -------------------------------------------------------- intervention spikes

async def interventions(conn: AsyncConnection, since: dt.datetime, until: dt.datetime) -> dict:
    """Turns, and supervisor interventions by type, between two moments."""
    replies = await fetch_one(conn, """
        select count(*) as n from turns t join conversations c on c.id = t.conversation_id
        where not c.is_test and t.started_at >= %s and t.started_at < %s""", (since, until))
    found = await fetch_all(conn, """
        select v.reason_code, count(*) as n from supervisor_verdicts v join conversations c on c.id = v.conversation_id
        where not c.is_test and v.verdict <> 'approve' and v.created_at >= %s and v.created_at < %s
        group by 1""", (since, until))
    return {"replies": replies["n"], "by_type": {r["reason_code"]: r["n"] for r in found}}


@every(900)
async def watch_interventions(tenant_id: uuid.UUID) -> None:
    """Compare the last 24 hours with the days before, per type and per reply, so a busy day is not a jump."""
    now = dt.datetime.now(dt.UTC)
    day = now - dt.timedelta(days=1)
    try:
        async with exclusive(f"interventions:{tenant_id}", wait=0), tenant_tx(tenant_id) as conn:
            usual = await interventions(conn, day - dt.timedelta(days=BASELINE_DAYS), day)
            if usual["replies"] < BASELINE_REPLIES:
                return
            last = await interventions(conn, day, now)
            for kind, n in last["by_type"].items():
                expected = usual["by_type"].get(kind, 0) / usual["replies"] * last["replies"]
                if n < SMALLEST_JUMP or n < JUMP * expected or n < expected + 3 * math.sqrt(expected):
                    continue
                if not await fetch_one(conn, "select 1 from alerts where kind='intervention_spike' and key=%s "
                                             "and created_at >= %s", (kind, day)):
                    await raise_alert(conn, tenant_id, "intervention_spike", kind, n, round(expected, 1))
    except Busy:
        pass


# -------------------------------------------------------------------- alerts

async def raise_alert(conn: AsyncConnection, tenant_id: uuid.UUID, kind: str, key: str, observed: float,
                      expected: float) -> uuid.UUID:
    a = await fetch_one(conn, "insert into alerts (tenant_id, kind, key, observed, expected) values (%s,%s,%s,%s,%s) "
                              "returning id", (tenant_id, kind, key, observed, expected))
    await enqueue(conn, tenant_id, "deliver_alert", {"alert_id": str(a["id"])})
    log.warning("alert %s for tenant %s: %s %s, usually %s", kind, tenant_id, observed, key, expected)
    return a["id"]


def message(a: dict) -> str:
    if a["kind"] == "hard_rule_violation":
        return f"A reviewer found {a['observed']:g} reply(s) that broke a hard rule."
    return (f"Supervisor interventions of type {a['key']} jumped to {a['observed']:g} in 24 hours; "
            f"{a['expected']:g} would be usual.")


async def address(conn: AsyncConnection, tenant_id: uuid.UUID) -> str | None:
    t = await fetch_one(conn, "select settings->'alerts'->>'url' as url from tenants where id=%s", (tenant_id,))
    return t["url"]


@job("deliver_alert")
async def deliver_alert(tenant_id: uuid.UUID, p: dict) -> None:
    async with tenant_tx(tenant_id) as conn:
        a = await fetch_one(conn, "select * from alerts where id=%s and delivery_status='queued'", (p["alert_id"],))
        url, secret = await address(conn, tenant_id), await vault.get(conn, tenant_id, "alerts")
    if a is None:
        return
    attempts, status, error, again = a["attempts"] + 1, "delivered", None, None
    if not url or not secret:
        status = "not configured"
    else:
        body = dumps({"id": a["id"], "kind": a["kind"], "key": a["key"], "observed": float(a["observed"]),
                      "expected": float(a["expected"]), "message": message(a), "created_at": a["created_at"]}).encode()
        try:
            async with outbound.client() as c:
                r = await c.post(url, content=body, headers={
                    "content-type": "application/json", "idempotency-key": str(a["id"]),
                    "x-cairn-signature": signature(secret, body, int(time.time()))})
            error = None if r.is_success else f"HTTP {r.status_code}"
        except httpx.HTTPError as e:
            error = str(e) or type(e).__name__
        if error:
            again = next_try(attempts)
            status = "queued" if again else "failed"
    async with tenant_tx(tenant_id) as conn:
        await conn.execute("""
            update alerts set delivery_status=%s, error=%s, attempts=%s,
              delivered_at=case when %s='delivered' then now() end where id=%s""",
            (status, error and error[:500], attempts, status, a["id"]))
        if again:
            await enqueue(conn, tenant_id, "deliver_alert", p, run_at=again)
