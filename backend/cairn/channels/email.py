"""Email channel (F1, V1).

Inbound: raw RFC 5322 messages (as delivered by any inbound-parse webhook)
are parsed, quoted history and signatures are stripped, and the thread is
preserved through Message-ID / In-Reply-To / References. Anyone can write any
From header, so it never verifies a customer; it only says where to reply.

Outbound: replies are threaded, signed with the company's DKIM key and written
to an outbox, which ``cairn.channels.smtp`` sends.
"""

from __future__ import annotations

import email
import email.policy
import email.utils
import hashlib
import re
import uuid
from email.message import EmailMessage
from html.parser import HTMLParser

from cairn.channels import delivery, smtp
from cairn.channels.message import Attachment, ChannelInfo, CustomerRef, Message
from cairn.db.core import fetch_one, tenant_tx
from cairn.jobs.queue import enqueue

MAX_RAW_BYTES = 15 * 1024 * 1024
MAX_TEXT = 100_000  # read this much of the body...
MAX_CONTENT = 4000  # ...and keep this much after quotes are removed, as in chat
MAX_REFERENCES = 50
_QUOTE_HEADER = re.compile(r"(On .+wrote:|-----Original Message-----|From: .+|Sent from my .+)", re.I)
_MESSAGE_ID = re.compile(r"<[^<>\s]{1,900}>")


def strip_reply(text: str) -> str:
    source, lines = (text or "")[:MAX_TEXT].splitlines(), []
    for i, line in enumerate(source):
        head = line[:500].strip()
        # Mail apps wrap a long "On <date>, <name> wrote:" over two lines.
        both = f"{head} {source[i + 1][:500].strip()}" if head.startswith("On ") and i + 1 < len(source) else head
        if _QUOTE_HEADER.fullmatch(head) or _QUOTE_HEADER.fullmatch(both) or head == "--":
            break
        if line.startswith(">"):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


class _TextOf(HTMLParser):
    """The text a reader would see, with a line per block element."""

    HIDDEN = {"script", "style", "head", "title", "template"}
    BLOCKS = {"p", "div", "br", "tr", "li", "ul", "ol", "table", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        self.hidden += tag in self.HIDDEN
        if tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.HIDDEN and self.hidden:
            self.hidden -= 1
        if tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(re.sub(r"\s+", " ", data))


def html_to_text(html: str) -> str:
    p = _TextOf()
    p.feed(html[:MAX_TEXT * 5])
    p.close()
    lines = (line.strip() for line in "".join(p.parts).splitlines())
    return "\n".join(line for line in lines if line)


def _sender_auth(msg, from_domain: str, trusted_relay: str | None) -> str:
    """What the company's own mail relay found out about the sender: "pass", "fail" or "none".

    Only the topmost Authentication-Results header counts, and only when that
    relay wrote it: a sender can add any others.
    """
    header = str(msg.get("Authentication-Results", ""))[:5000]
    # Comments and quoted strings can carry text the sender chose.
    header = re.sub(r"\([^()]*\)", " ", re.sub(r'"[^"]*"', "_", header))
    server, *results = [part.strip().lower() for part in header.split(";")]
    if not trusted_relay or not server or server.split()[0] != trusted_relay.lower():
        return "none"

    def aligned(domain: str) -> bool:
        domain = domain.rpartition("@")[2]
        return "." in domain and (from_domain == domain or from_domain.endswith("." + domain))

    passed = False
    for r in results:
        method = re.match(r"(dmarc|dkim|spf)\s*=\s*(\w+)", r)
        if not method:
            continue
        props = dict(re.findall(r"((?:header|smtp)\.\w+)\s*=\s*(\S+)", r))
        if method[1] == "dmarc" and method[2] == "fail":
            return "fail"
        who = {"dmarc": props.get("header.from"), "dkim": props.get("header.d") or props.get("header.i"),
               "spf": props.get("smtp.mailfrom")}[method[1]]
        passed |= method[2] == "pass" and aligned(who or "")
    return "pass" if passed else "fail"


def _is_automatic(msg) -> bool:
    """Out-of-office notes, bounces and newsletters: answering one can start a loop (RFC 3834)."""
    return (str(msg.get("Auto-Submitted", "no")).strip().lower() != "no"
            or str(msg.get("Precedence", "")).strip().lower() in ("bulk", "junk", "list", "auto_reply")
            or "List-Id" in msg or str(msg.get("Return-Path", "")).strip() == "<>")


def parse_inbound(raw: bytes | str, tenant_id: str, *, trusted_relay: str | None = None) -> Message:
    raw = raw if isinstance(raw, bytes) else raw.encode()
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, addr = email.utils.parseaddr(str(msg.get("From", "")))
    addr = addr.lower()
    body = msg.get_body(preferencelist=("plain", "html"))
    text = ""
    if body is not None:
        try:
            text = body.get_content()
        except LookupError:  # a character set nobody has heard of
            text = (body.get_payload(decode=True) or b"").decode(errors="replace")
        if body.get_content_type() == "text/html":
            text = html_to_text(text)
    attachments = [
        Attachment(filename=p.get_filename() or "attachment", content_type=p.get_content_type(),
                   size=len(p.get_payload(decode=True) or b""))
        for p in msg.iter_attachments()
    ]
    mid = str(msg.get("Message-ID", "")).strip()
    refs = _MESSAGE_ID.findall(str(msg.get("References", "")))[:MAX_REFERENCES]
    in_reply_to = next(iter(_MESSAGE_ID.findall(str(msg.get("In-Reply-To", "")))), None)
    envelope = {
        "message_id": mid,
        "message_key": hashlib.sha256(mid.encode() or raw).hexdigest(),
        "in_reply_to": in_reply_to,
        "references": refs,
        "thread_root": refs[0] if refs else in_reply_to or mid,
        "subject": str(msg.get("Subject", ""))[:500],
        "to": str(msg.get("To", ""))[:1000],
        "from": addr,
        "sender_auth": _sender_auth(msg, smtp.domain_of(addr), trusted_relay),
        "automatic": _is_automatic(msg),
    }
    return Message(tenant_id=tenant_id, channel=ChannelInfo(type="email", envelope=envelope),
                   customer=CustomerRef(email=addr or None, name=name[:200] or None),
                   content=strip_reply(text)[:MAX_CONTENT], attachments=attachments)


def build_reply(*, from_addr: str, to_addr: str, subject: str, body: str, in_reply_to: str | None,
                references: list[str], domain: str) -> tuple[EmailMessage, str]:
    # CRLF line endings and 7-bit bodies: what is signed is byte for byte what arrives.
    m = EmailMessage(policy=email.policy.SMTP.clone(cte_type="7bit"))
    mid = email.utils.make_msgid(domain=domain)
    subject = " ".join(subject.split())
    m["From"] = from_addr
    m["To"] = to_addr
    m["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    m["Message-ID"] = mid
    m["Date"] = email.utils.formatdate(localtime=False)
    m["Auto-Submitted"] = "auto-replied"
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
        m["References"] = " ".join([*references, in_reply_to] if in_reply_to not in references else references)
    m.set_content(body)
    return m, mid


async def find_thread(tenant_id: uuid.UUID, envelope: dict) -> uuid.UUID | None:
    """The conversation this email continues, or None to start a new one.

    Knowing a Message-ID is not enough: people are CC'd and mail is forwarded.
    The sender must be the only customer on the thread, and once the thread has
    verified them, the email must also quote one of our own replies (which went
    to that address alone) or be vouched for by the company's relay.
    """
    sender, auth = envelope.get("from"), envelope.get("sender_auth", "none")
    ids = [i for i in [envelope.get("thread_root"), envelope.get("in_reply_to"), *envelope.get("references", [])] if i]
    if not ids or not sender or auth == "fail":
        return None
    async with tenant_tx(tenant_id) as conn:
        row = await fetch_one(conn, """
            with ours as (select conversation_id as id from outbox_emails
                          where message_id = any(%(ids)s) and lower(to_addr) = %(sender)s),
            known as (select id from conversations where external_thread_id = any(%(ids)s))
            select c.id from conversations c
            where c.id in (select id from ours union select id from known) and c.channel = 'email' and not c.is_test
              and (c.id in (select id from ours) or %(auth)s = 'pass'
                   or not coalesce((c.state#>>'{facts,verified}')::boolean, false))
              and (select array_agg(distinct m.metadata#>>'{channel,envelope,from}') from messages m
                   where m.conversation_id = c.id and m.role = 'customer') = array[%(sender)s]
            order by c.started_at limit 1""", {"ids": ids, "sender": sender, "auth": auth})
    return row["id"] if row else None


# ------------------------------------------------------- taking mail in once

async def claim(tenant_id: uuid.UUID, message_key: str) -> dict | None:
    """Reserve an inbound email. Returns None when it is ours to handle, else what is known about it."""
    async with tenant_tx(tenant_id) as conn:
        # A claim that never finished belongs to a crashed request and may be taken over.
        mine = await fetch_one(conn, """
            insert into inbound_emails (tenant_id, message_key) values (%s,%s)
            on conflict (tenant_id, message_key) do update set received_at = now()
              where inbound_emails.processed_at is null and inbound_emails.received_at < now() - interval '5 minutes'
            returning message_key""", (tenant_id, message_key))
        if mine:
            return None
        return await fetch_one(conn, "select conversation_id, processed_at from inbound_emails where message_key=%s",
                               (message_key,))


async def settle(tenant_id: uuid.UUID, message_key: str, conversation_id: uuid.UUID | None) -> None:
    async with tenant_tx(tenant_id) as conn:
        await conn.execute("update inbound_emails set processed_at=now(), conversation_id=%s where message_key=%s",
                           (conversation_id, message_key))


async def release(tenant_id: uuid.UUID, message_key: str) -> None:
    """Handling failed: let the relay's retry in, unless the message was already stored with its turn."""
    async with tenant_tx(tenant_id) as conn:
        await conn.execute("""
            update inbound_emails i set processed_at = now(), conversation_id = m.conversation_id from messages m
            where i.message_key = %(k)s and m.role = 'customer' and m.channel = 'email'
              and m.metadata#>>'{channel,envelope,message_key}' = %(k)s""", {"k": message_key})
        await conn.execute("delete from inbound_emails where message_key=%s and processed_at is null", (message_key,))


# ------------------------------------------------------------------ replying

@delivery.sender("email")
async def deliver(tenant_id: uuid.UUID, conv: dict, msg: dict) -> None:
    """Reply on the thread of the customer's latest email."""
    async with tenant_tx(tenant_id) as conn:
        last = await fetch_one(conn, """
            select metadata from messages where conversation_id=%s and role='customer'
            order by created_at desc limit 1""", (conv["id"],))
        t = await fetch_one(conn, "select slug from tenants where id=%s", (tenant_id,))
        address = (await smtp.settings(conn, tenant_id)).get("from_address")
    env = last["metadata"]["channel"]["envelope"]
    inbound = Message(tenant_id=str(tenant_id), channel=ChannelInfo(type="email", envelope=env),
                      customer=CustomerRef(email=env.get("from")), content="")
    # Without a support address the row is kept, marked "not_configured", from a placeholder that cannot exist.
    await queue_reply(tenant_id, conv["id"], inbound, msg["content"], address or f"support@{t['slug']}.invalid",
                      reply_to=msg["id"])


async def queue_reply(tenant_id: uuid.UUID, conversation_id: uuid.UUID, inbound: Message, body: str,
                      support_addr: str, reply_to: uuid.UUID | None = None) -> dict | None:
    """Write the reply to the outbox and queue it for sending. A second call for one message does nothing."""
    env = inbound.channel.envelope
    domain = smtp.domain_of(support_addr)
    async with tenant_tx(tenant_id) as conn:
        cfg = await smtp.settings(conn, tenant_id)
        m, mid = build_reply(from_addr=email.utils.formataddr((cfg.get("from_name") or "", support_addr)),
                             to_addr=inbound.customer.email or "", subject=env.get("subject", ""), body=body,
                             in_reply_to=env.get("message_id"), references=env.get("references", []), domain=domain)
        raw, signed = await smtp.sign(conn, tenant_id, m.as_bytes(), domain)
        conv = await fetch_one(conn, "select customer_id from conversations where id=%s", (conversation_id,))
        problem = smtp.cannot_send(cfg)
        row = await fetch_one(conn, """
            insert into outbox_emails (tenant_id, conversation_id, customer_id, to_addr, from_addr, subject, body,
              message_id, in_reply_to, references_hdr, raw, dkim_signed, reply_to, status, error)
            values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            on conflict (tenant_id, reply_to) do nothing returning id, message_id, dkim_signed, status""",
            (tenant_id, conversation_id, conv["customer_id"], inbound.customer.email or "", support_addr, m["Subject"],
             body, mid, env.get("message_id"), m["References"], raw.decode(errors="replace"), signed, reply_to,
             "not_configured" if problem else "queued", problem))
        if row and not problem:
            await enqueue(conn, tenant_id, "send_email", {"outbox_id": str(row["id"])})
    return row
