"""Delivering a hand-off to the company's help desk, and saying honestly how it went.

``settings.handoff`` on the tenant is one of
  {"type": "none"}
  {"type": "webhook", "url": ...}         the sealed "handoff" secret signs each request
  {"type": "zendesk", "subdomain": ...}   the sealed "handoff" secret is an OAuth access token
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
import uuid

import httpx

from cairn.db.core import dumps, fetch_one, tenant_tx
from cairn.jobs.backoff import next_try
from cairn.jobs.queue import enqueue
from cairn.jobs.registry import job
from cairn.security import outbound, vault

log = logging.getLogger("cairn.handoff")


async def settings(conn, tenant_id: uuid.UUID) -> dict:
    t = await fetch_one(conn, "select settings->'handoff' as handoff from tenants where id=%s", (tenant_id,))
    return t["handoff"] or {"type": "none"}


def signature(secret: bytes, body: bytes, at: int) -> str:
    """The receiver recomputes HMAC-SHA256 of "<t>.<raw body>" and should refuse an old t."""
    return f"t={at},v1={hmac.new(secret, f'{at}.'.encode() + body, hashlib.sha256).hexdigest()}"


async def _webhook(c: httpx.AsyncClient, cfg: dict, secret: bytes, h: dict) -> tuple[httpx.Response, str | None]:
    body = dumps({"id": h["id"], "conversation_id": h["conversation_id"], "created_at": h["created_at"],
                  "reason": h["reason"], "reason_code": h["reason_code"],
                  "customer": {"name": h["name"], "email": h["email"]}, "transcript": h["transcript"]}).encode()
    return await c.post(cfg["url"], content=body, headers={
        "content-type": "application/json", "idempotency-key": str(h["id"]),
        "x-cairn-signature": signature(secret, body, int(time.time()))}), None


async def _zendesk(c: httpx.AsyncClient, cfg: dict, secret: bytes, h: dict) -> tuple[httpx.Response, str | None]:
    base = f"https://{cfg['subdomain']}.zendesk.com"
    lines = "\n\n".join(f"{m['role'].replace('_', ' ')}: {m['content']}" for m in h["transcript"])
    ticket = {"subject": f"Conversation handed over: {h['reason']}"[:150], "external_id": str(h["conversation_id"]),
              "tags": ["cairn", h["reason_code"]],
              # A private note: a public comment would be mailed to the customer.
              "comment": {"public": False, "body": f"Reason: {h['reason']}\n\n{lines}"[:60_000]}}
    if h["email"]:
        ticket["requester"] = {"name": h["name"] or h["email"], "email": h["email"]}
    r = await c.post(f"{base}/api/v2/tickets", json={"ticket": ticket}, headers={
        "authorization": f"Bearer {secret.decode()}", "idempotency-key": str(h["id"])})
    return r, f"{base}/agent/tickets/{r.json()['ticket']['id']}" if r.is_success else None


_DESKS = {"webhook": _webhook, "zendesk": _zendesk}


@job("deliver_handoff")
async def deliver_handoff(tenant_id: uuid.UUID, p: dict) -> None:
    async with tenant_tx(tenant_id) as conn:
        h = await fetch_one(conn, """
            select h.*, c.display_name as name, c.email from handoffs h left join customers c on c.id = h.customer_id
            where h.id=%s""", (p["handoff_id"],))
        cfg = await settings(conn, tenant_id)
        secret = await vault.get(conn, tenant_id, "handoff") if cfg["type"] in _DESKS else None
    if h is None or h["delivery_status"] != "queued":  # erased, or already dealt with
        return
    attempts, status, error, ref, again = h["attempts"] + 1, "delivered", None, None, None
    if secret is None:
        status = "not configured"
    else:
        try:
            async with outbound.client() as c:
                r, ref = await _DESKS[cfg["type"]](c, cfg, secret, h)
            error = None if r.is_success else f"HTTP {r.status_code}"
        except httpx.HTTPError as e:
            error = str(e) or type(e).__name__
        except (ValueError, KeyError, TypeError):
            error = "the help desk's answer could not be read"
        if error:
            again = next_try(attempts)
            status = "queued" if again else "failed"
            log.warning("handoff %s not delivered (attempt %d): %s", h["id"], attempts, error)
    async with tenant_tx(tenant_id) as conn:
        await conn.execute("""
            update handoffs set delivery_status=%s, error=%s, attempts=%s, external_ref=%s,
              delivered_at=case when %s='delivered' then now() end where id=%s""",
            (status, error and error[:500], attempts, ref, status, h["id"]))
        if again:
            await enqueue(conn, tenant_id, "deliver_handoff", p, run_at=again)
