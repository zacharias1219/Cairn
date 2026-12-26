"""Weekly reviews and alerts (section 12)."""

from __future__ import annotations

import datetime as dt
import uuid

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from cairn.api.deps import Principal, admin, audit, person_builder, viewer
from cairn.db.core import Jsonb, fetch_all, fetch_one, tenant_tx
from cairn.insights import monitoring
from cairn.security import outbound, vault
from cairn.security.crypto import random_token

router = APIRouter()


@router.get("/reviews")
async def review_list(week: dt.date | None = None, p: Principal = Depends(viewer)):
    """The conversations drawn for a week (the latest by default), unread ones first."""
    async with tenant_tx(p.tenant_id) as conn:
        return await monitoring.reviews(conn, week)


class ReviewBody(BaseModel):
    """How many of the agent's replies in this conversation broke a rule."""
    hard_rule_violations: int = Field(ge=0)
    soft_policy_violations: int = Field(ge=0)
    note: str | None = Field(default=None, max_length=2000)


@router.post("/reviews/{sample_id}")
async def review_record(sample_id: uuid.UUID, body: ReviewBody, p: Principal = Depends(person_builder)):
    async with tenant_tx(p.tenant_id) as conn:
        s = await fetch_one(conn, "select replies from review_samples where id=%s for update", (sample_id,))
        if s is None:
            raise HTTPException(404, "not found")
        if max(body.hard_rule_violations, body.soft_policy_violations) > s["replies"]:
            raise HTTPException(422, f"this conversation has only {s['replies']} replies")
        done = await monitoring.record_review(conn, p.tenant_id, sample_id, hard=body.hard_rule_violations,
                                              soft=body.soft_policy_violations, note=body.note, by=p.label)
        await audit(conn, p, "review.record", f"review:{sample_id}", body.model_dump(exclude={"note"}))
    return done


@router.get("/alerts")
async def alert_list(all: bool = False, p: Principal = Depends(viewer)):
    """Alerts nobody has acknowledged, or with ``all`` the latest 200."""
    async with tenant_tx(p.tenant_id) as conn:
        rows = await fetch_all(conn, f"""
            select id, kind, key, observed, expected, delivery_status, error, created_at, acknowledged_at,
              approver_label as acknowledged_by
            from alerts {'' if all else 'where acknowledged_at is null'} order by created_at desc limit 200""")
        waiting = await fetch_one(conn, "select count(*) as n from alerts where acknowledged_at is null")
    return {"items": [{**a, "message": monitoring.message(a)} for a in rows], "open": waiting["n"]}


@router.post("/alerts/{alert_id}/ack")
async def alert_acknowledge(alert_id: uuid.UUID, p: Principal = Depends(person_builder)):
    async with tenant_tx(p.tenant_id) as conn:
        a = await fetch_one(conn, "select acknowledged_at from alerts where id=%s for update", (alert_id,))
        if a is None:
            raise HTTPException(404, "not found")
        if a["acknowledged_at"] is None:
            await conn.execute("update alerts set acknowledged_at=now(), approver_label=%s where id=%s", (p.label, alert_id))
            await audit(conn, p, "alert.acknowledge", f"alert:{alert_id}")
    return {"ok": True}


async def _settings(conn, p: Principal) -> dict:
    last = await fetch_one(conn, "select error, created_at from alerts where error is not null order by created_at desc limit 1")
    return {"url": await monitoring.address(conn, p.tenant_id), "last_error": last}


@router.get("/settings/alerts")
async def alerts_get(p: Principal = Depends(viewer)):
    async with tenant_tx(p.tenant_id) as conn:
        return await _settings(conn, p)


class AlertsBody(BaseModel):
    url: str | None = Field(max_length=2000)
    rotate_secret: bool = False


@router.put("/settings/alerts")
async def alerts_put(body: AlertsBody, p: Principal = Depends(admin)):
    """Where alerts are posted; null for nowhere. A new address's signing secret is returned once."""
    if body.url:
        try:
            await outbound.check(body.url)
        except httpx.TransportError as e:
            raise HTTPException(422, str(e)) from e
    shown = {}
    async with tenant_tx(p.tenant_id) as conn:
        if not body.url:
            await vault.forget(conn, "alerts")
        elif body.rotate_secret or await monitoring.address(conn, p.tenant_id) != body.url:
            shown = {"signing_secret": random_token("whsec", 32)}
            await vault.put(conn, p.tenant_id, "alerts", shown["signing_secret"].encode())
        await conn.execute("update tenants set settings = settings || %s where id=%s",
                           (Jsonb({"alerts": {"url": body.url or None}}), p.tenant_id))
        await audit(conn, p, "settings.alerts", "tenant", {"url": body.url or None})
        return {**await _settings(conn, p), **shown}
