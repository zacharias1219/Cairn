"""Outgoing email: the tenant's address, its DKIM key, and the job that sends the outbox."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import logging
import smtplib
import ssl
import uuid
from urllib.parse import parse_qs, unquote, urlsplit

import dkim
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from psycopg import AsyncConnection

from cairn.config import get_settings
from cairn.db.core import fetch_one, tenant_tx
from cairn.jobs.backoff import next_try
from cairn.jobs.queue import enqueue
from cairn.jobs.registry import job
from cairn.security import vault

log = logging.getLogger("cairn.smtp")
SIGNED_HEADERS = [b"from", b"to", b"subject", b"date", b"message-id", b"in-reply-to", b"references"]


def domain_of(address: str) -> str:
    return address.rpartition("@")[2].lower()


async def settings(conn: AsyncConnection, tenant_id: uuid.UUID) -> dict:
    """{from_address, from_name, trusted_relay}, each possibly missing."""
    t = await fetch_one(conn, "select settings->'email' as email from tenants where id=%s", (tenant_id,))
    return t["email"] or {}


def cannot_send(email_settings: dict) -> str | None:
    """Why nothing can be sent, or None when it can."""
    if not email_settings.get("from_address"):
        return "No support address is set for this company"
    if not get_settings().smtp_url:
        return "No SMTP server is configured (CAIRN_SMTP_URL)"
    return None


# -------------------------------------------------------------------- DKIM

async def dkim_info(conn: AsyncConnection) -> dict | None:
    m = await vault.meta(conn, "dkim")
    if m is None:
        return None
    return {"domain": m["domain"], "selector": m["selector"], "created_at": m["created_at"],
            "record": {"type": "TXT", "name": f"{m['selector']}._domainkey.{m['domain']}",
                       "value": f"v=DKIM1; k=rsa; p={m['public_key']}"}}


async def generate_dkim(conn: AsyncConnection, tenant_id: uuid.UUID, domain: str) -> None:
    key = await asyncio.to_thread(rsa.generate_private_key, public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                            serialization.NoEncryption())
    public = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    # A new selector each time: the old record can stay published while mail signed with it is in flight.
    selector = f"cairn{dt.datetime.now(dt.UTC):%Y%m%d}{uuid.uuid4().hex[:4]}"
    await vault.put(conn, tenant_id, "dkim", pem,
                    {"domain": domain, "selector": selector, "public_key": base64.b64encode(public).decode()})


async def sign(conn: AsyncConnection, tenant_id: uuid.UUID, raw: bytes, domain: str) -> tuple[bytes, bool]:
    """Sign with the tenant's key when it has one for this domain."""
    m = await vault.meta(conn, "dkim")
    if m is None or m["domain"] != domain:
        return raw, False
    key = await vault.get(conn, tenant_id, "dkim")
    signature = dkim.sign(raw, m["selector"].encode(), domain.encode(), key, canonicalize=(b"relaxed", b"relaxed"),
                          include_headers=SIGNED_HEADERS)
    return signature + raw, True


# ----------------------------------------------------------------- sending

class Refused(Exception):
    """The mail server will never accept this message."""


def _send(url: str, from_addr: str, to_addr: str, raw: bytes) -> None:
    """smtps://user:pass@host uses TLS from the start; smtp:// requires STARTTLS.

    ``?tls=off`` is for a relay on the same machine or a test.
    """
    u = urlsplit(url)
    tls_off = parse_qs(u.query).get("tls") == ["off"]
    ctx = ssl.create_default_context()
    if u.scheme == "smtps":
        server = smtplib.SMTP_SSL(u.hostname, u.port or 465, timeout=30, context=ctx)
    else:
        server = smtplib.SMTP(u.hostname, u.port or 587, timeout=30)
    with server:
        if u.scheme != "smtps" and not tls_off:
            server.starttls(context=ctx)
        if u.username:
            server.login(unquote(u.username), unquote(u.password or ""))
        try:
            server.sendmail(from_addr, [to_addr], raw)
        except smtplib.SMTPRecipientsRefused as e:
            code, why = e.recipients[to_addr]
            why = f"{code} {why.decode(errors='replace')}"
            raise (Refused if code >= 500 else ConnectionError)(why) from e
        except (smtplib.SMTPDataError, smtplib.SMTPSenderRefused) as e:
            why = f"{e.smtp_code} {bytes(e.smtp_error).decode(errors='replace')}"
            raise (Refused if e.smtp_code >= 500 else ConnectionError)(why) from e


@job("send_email")
async def send_email(tenant_id: uuid.UUID, p: dict) -> None:
    """Send one outbox row and record what happened on it.

    A crash between the server's "250" and our update sends it again with the
    same Message-ID, which receiving servers treat as one message.
    """
    async with tenant_tx(tenant_id) as conn:
        row = await fetch_one(conn, "select * from outbox_emails where id=%s", (p["outbox_id"],))
        problem = cannot_send(await settings(conn, tenant_id))
    if row is None or row["status"] != "queued":  # erased, or already dealt with
        return
    attempts, status, error, again = row["attempts"] + 1, "sent", None, None
    if problem:
        status, error = "not_configured", problem
    else:
        try:
            await asyncio.to_thread(_send, get_settings().smtp_url, row["from_addr"], row["to_addr"], row["raw"].encode())
        except Refused as e:
            status, error = "failed", str(e)
        except (OSError, smtplib.SMTPException) as e:
            again = next_try(attempts)
            status, error = "queued" if again else "failed", f"{type(e).__name__}: {e}"
            log.warning("email %s not sent (attempt %d): %s", row["id"], attempts, type(e).__name__)
    async with tenant_tx(tenant_id) as conn:
        await conn.execute("update outbox_emails set status=%s, error=%s, attempts=%s, "
                           "sent_at=case when %s='sent' then now() end where id=%s",
                           (status, error and error[:500], attempts, status, row["id"]))
        if again:
            await enqueue(conn, tenant_id, "send_email", p, run_at=again)
