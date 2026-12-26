"""Email: who may continue a thread, and whether a reply really left."""

import email
import secrets
import time

import dkim
import pytest

from cairn.channels.email import parse_inbound
from cairn.config import get_settings
from cairn.jobs import worker

from .fake_smtp import FakeSmtp
from .helpers import one, rows
from .test_access import http, make_key

SUPPORT = "help@acme-outfitters.example"


@pytest.fixture
async def inbound(client, acme, sandbox):
    """Post a raw email the way the company's mail relay does."""
    key = (await make_key(client, "email:inbound"))["authorization"].removeprefix("Bearer ")

    async def post(body: str, sender: str, *, mid: str | None = None, refs: str = "", headers: str = "",
                   ctype: str = "text/plain; charset=utf-8", status: int = 200) -> dict:
        mid = mid or f"<{secrets.token_hex(8)}@mail.example>"
        raw = (f"{headers}From: Someone <{sender}>\r\nTo: {SUPPORT}\r\nSubject: Order question\r\nMessage-ID: {mid}\r\n"
               + (f"In-Reply-To: {refs.split()[-1]}\r\nReferences: {refs}\r\n" if refs else "")
               + f"Content-Type: {ctype}\r\n\r\n{body}\r\n").encode()
        async with http({"x-cairn-key": key}) as c:
            r = await c.post("/v1/email/inbound/acme", content=raw)
        assert r.status_code == status, r.text
        return r.json()
    return post


@pytest.fixture
async def mail_settings(client):
    async def put(**kw):
        r = await client.put("/api/settings/email", json={"from_address": SUPPORT, "from_name": "Acme Help", **kw})
        assert r.status_code == 200, r.text
        return r.json()
    yield put
    await client.put("/api/settings/email", json={"from_address": None})


@pytest.fixture
async def smtp_url(monkeypatch):
    def use(url: str | None):
        monkeypatch.setattr(get_settings(), "smtp_url", url)
    use(None)
    await worker.run_pending()  # replies left over from earlier tests
    return use


def fresh(sandbox, first_name: str = "sam") -> tuple[str, str]:
    """Give a sandbox order to a brand-new customer. Returns (address, order id)."""
    order = next(o for o in sandbox.orders.values() if o["customer_email"].startswith(first_name))
    order["customer_email"] = f"{first_name}-{secrets.token_hex(4)}@example.com"
    return order["customer_email"], order["order_id"]


async def our_reply(tid, conversation_id) -> str:
    await worker.run_pending()
    return (await one(tid, "select message_id from outbox_emails where conversation_id=%s order by created_at desc "
                           "limit 1", (conversation_id,)))["message_id"]


# ------------------------------------------------------- continuing a thread

async def test_a_reply_from_the_same_person_continues_the_thread(inbound, acme):
    who = f"{secrets.token_hex(4)}@example.com"
    a = await inbound("Is shipping free?", who, mid="<t1@mail.example>")
    b = await inbound("And to Canada?", who, refs=f"<t1@mail.example> {await our_reply(acme, a['conversation_id'])}")
    assert b["conversation_id"] == a["conversation_id"]


async def test_a_stranger_who_knows_the_thread_cannot_act_on_it(inbound, acme, sandbox):
    leo, order = fresh(sandbox, "leo")
    a = await inbound(f"I want a refund for order {order}, my email is {leo}", leo)
    ours = await our_reply(acme, a["conversation_id"])
    assert (await one(acme, "select state from conversations where id=%s", (a["conversation_id"],)))["state"]["pending_action"]
    b = await inbound("yes", "stranger@evil.example", refs=ours)
    assert b["conversation_id"] != a["conversation_id"]
    assert not sandbox.orders[order].get("refunded_amount")
    assert not await rows(acme, "select id from tool_calls where tool_name='issue_refund' and conversation_id = any(%s)",
                          ([a["conversation_id"], b["conversation_id"]],))


async def test_a_forged_sender_without_our_reply_cannot_continue_a_verified_thread(inbound, acme, sandbox):
    """Anyone CC'd on the first email knows its Message-ID. Only the customer received our answer."""
    leo, order = fresh(sandbox, "leo")
    a = await inbound(f"I want a refund for order {order}, my email is {leo}", leo, mid="<cc-ed@mail.example>")
    assert (await one(acme, "select state from conversations where id=%s", (a["conversation_id"],)))["state"]["facts"]["verified"]
    forged = await inbound("yes", leo, refs="<cc-ed@mail.example>")
    assert forged["conversation_id"] != a["conversation_id"]
    real = await inbound("yes", leo, refs=await our_reply(acme, a["conversation_id"]))
    assert real["conversation_id"] == a["conversation_id"]


async def test_a_from_header_never_counts_as_verified(inbound, acme):
    a = await inbound("Is shipping free?", "maya.chen@example.com")
    state = (await one(acme, "select state from conversations where id=%s", (a["conversation_id"],)))["state"]
    assert not state.get("facts", {}).get("verified")


RELAY = "mx.acme.example"
AUTH_CASES = [
    # (headers, expected)
    (f"Authentication-Results: {RELAY}; dmarc=pass header.from=example.com\r\n", "pass"),
    (f"Authentication-Results: {RELAY}; dkim=pass header.d=example.com; spf=none\r\n", "pass"),
    (f"Authentication-Results: {RELAY}; spf=pass smtp.mailfrom=bounce@example.com\r\n", "pass"),
    (f"Authentication-Results: {RELAY}; dmarc=fail header.from=example.com; dkim=pass header.d=example.com\r\n", "fail"),
    (f"Authentication-Results: {RELAY}; dkim=pass header.d=evil.example; spf=pass smtp.mailfrom=evil.example\r\n", "fail"),
    # Another server's word, or one the sender wrote below the relay's own, counts for nothing.
    ("Authentication-Results: mx.evil.example; dmarc=pass header.from=example.com\r\n", "none"),
    (f"Authentication-Results: {RELAY}; dmarc=fail header.from=example.com\r\n"
     f"Authentication-Results: {RELAY}; dmarc=pass header.from=example.com\r\n", "fail"),
    # A result smuggled inside a quoted address or a comment.
    (f'Authentication-Results: {RELAY}; spf=pass smtp.mailfrom="x; dmarc=pass header.from=example.com"@evil.example\r\n', "fail"),
    (f"Authentication-Results: {RELAY}; spf=fail (x; dmarc=pass header.from=example.com)\r\n", "fail"),
    ("", "none"),
]


@pytest.mark.parametrize("headers,expected", AUTH_CASES)
def test_only_the_trusted_relay_says_who_sent_it(headers, expected):
    raw = f"{headers}From: a@example.com\r\nMessage-ID: <x@y>\r\n\r\nhi".encode()
    assert parse_inbound(raw, "t", trusted_relay=RELAY).channel.envelope["sender_auth"] == expected
    assert parse_inbound(raw, "t").channel.envelope["sender_auth"] == "none"


async def test_mail_the_relay_calls_forged_is_kept_apart_from_the_customer(inbound, acme, mail_settings):
    await mail_settings(trusted_relay=RELAY)
    who = f"{secrets.token_hex(4)}@example.com"
    a = await inbound("Is shipping free?", who)
    forged = await inbound("hello again", who, refs=await our_reply(acme, a["conversation_id"]),
                           headers=f"Authentication-Results: {RELAY}; dmarc=fail header.from=example.com\r\n")
    conv = await one(acme, "select id::text, customer_id from conversations where id=%s", (forged["conversation_id"],))
    assert conv["id"] != a["conversation_id"] and conv["customer_id"] is None


# ------------------------------------------------------------- what arrives

async def test_the_same_email_delivered_twice_is_answered_once(inbound, acme):
    mid, who = f"<{secrets.token_hex(6)}@mail.example>", f"{secrets.token_hex(4)}@example.com"
    a = await inbound("Is shipping free?", who, mid=mid)
    b = await inbound("Is shipping free?", who, mid=mid)
    assert b["duplicate"] and b["conversation_id"] == a["conversation_id"]
    await worker.run_pending()
    assert len(await rows(acme, "select id from outbox_emails where conversation_id=%s", (a["conversation_id"],))) == 1


async def test_a_failed_delivery_can_be_retried_by_the_relay(inbound, acme, monkeypatch):
    from cairn.api.routes import public

    async def down(*a, **k):
        raise RuntimeError("database went away")

    real, mid = public.handle_message, f"<{secrets.token_hex(6)}@mail.example>"
    monkeypatch.setattr(public, "handle_message", down)
    with pytest.raises(RuntimeError):
        await inbound("Is shipping free?", "retry@example.com", mid=mid)
    monkeypatch.setattr(public, "handle_message", real)
    assert (await inbound("Is shipping free?", "retry@example.com", mid=mid))["reply"]


@pytest.mark.parametrize("header", ["Auto-Submitted: auto-replied", "Precedence: bulk", "List-Id: <news.example>",
                                    "Return-Path: <>"])
async def test_automatic_mail_gets_no_answer(inbound, header):
    r = await inbound("I am out of the office", "away@example.com", headers=header + "\r\n")
    assert r["ignored"] and "reply" not in r


async def test_mail_from_our_own_support_address_gets_no_answer(inbound, mail_settings):
    await mail_settings()
    assert (await inbound("hello", SUPPORT.upper()))["ignored"]


async def test_a_huge_email_is_cut_short_and_answered_quickly(inbound, acme):
    t = time.perf_counter()
    r = await inbound("a1@" * 40_000 + "\r\n" + "On " + "wrote:  " * 20_000, "big@example.com")
    assert time.perf_counter() - t < 5
    m = await one(acme, "select content from messages where conversation_id=%s and role='customer'", (r["conversation_id"],))
    assert len(m["content"]) <= 4000


def test_an_html_only_email_reads_as_its_text():
    html = ("<html><head><style>p{color:red}</style><title>T</title></head><body><p>Hi &amp; hello</p>"
            "<p>Where is <b>A1002</b>?<br>Thanks</p><script>alert(1)</script></body></html>")
    raw = f"From: a@example.com\r\nMessage-ID: <h@x>\r\nContent-Type: text/html; charset=utf-8\r\n\r\n{html}".encode()
    assert parse_inbound(raw, "t").content == "Hi & hello\nWhere is A1002?\nThanks"


def test_a_quote_header_wrapped_over_two_lines_is_removed():
    raw = (b"From: a@example.com\r\nMessage-ID: <w@x>\r\n\r\nYes please\r\n\r\nOn Mon, 1 Jun 2026 at 10:00, Acme Help "
           b"<\r\nhelp@acme.example> wrote:\r\n> Do you want it?\r\n")
    assert parse_inbound(raw, "t").content == "Yes please"


# ----------------------------------------------------------------- sending

async def outbox(tid, conversation_id) -> dict:
    return await one(tid, "select * from outbox_emails where conversation_id=%s order by created_at desc limit 1",
                     (conversation_id,))


async def test_a_reply_is_sent_from_the_companys_address_and_signed(inbound, acme, client, mail_settings, smtp_url):
    await mail_settings()
    r = await client.post("/api/settings/email/dkim", json={})
    assert r.status_code == 200, r.text
    record = r.json()["record"]
    assert record["name"] == f"{r.json()['selector']}._domainkey.acme-outfitters.example"
    who = f"{secrets.token_hex(4)}@example.com"
    async with FakeSmtp().running() as server:
        smtp_url(f"smtp://127.0.0.1:{server.port}?tls=off")
        a = await inbound("Is shipping free? Café délivery", who, mid="<sent1@mail.example>")
        await worker.run_pending()
        row = await outbox(acme, a["conversation_id"])
        assert (row["status"], row["error"]) == ("sent", None) and row["sent_at"]
        await worker.run_pending()
    [(sender, to, raw)] = server.messages
    assert (sender, to) == (SUPPORT, who)
    msg = email.message_from_bytes(raw)
    assert msg["From"] == f"Acme Help <{SUPPORT}>" and msg["In-Reply-To"] == "<sent1@mail.example>"
    assert msg["Auto-Submitted"] == "auto-replied"
    names = []

    def dns(name, timeout=5):
        names.append(name.decode().rstrip("."))
        return record["value"].encode()

    assert dkim.verify(raw, dnsfunc=dns), "the signature checks out against the DNS record we told them to publish"
    assert names == [record["name"]]
    assert not dkim.verify(raw.replace(b"Order question", b"Something else"), dnsfunc=dns)


async def test_without_an_smtp_server_the_outbox_says_so(inbound, acme, mail_settings, smtp_url):
    await mail_settings()
    a = await inbound("Is shipping free?", "nosmtp@example.com")
    await worker.run_pending()
    row = await outbox(acme, a["conversation_id"])
    assert row["status"] == "not_configured" and row["sent_at"] is None and "SMTP" in row["error"]


async def test_without_a_support_address_nothing_is_sent(inbound, acme, smtp_url):
    async with FakeSmtp().running() as server:
        smtp_url(f"smtp://127.0.0.1:{server.port}?tls=off")
        a = await inbound("Is shipping free?", "noaddr@example.com")
        await worker.run_pending()
    row = await outbox(acme, a["conversation_id"])
    assert row["status"] == "not_configured" and "support address" in row["error"] and not server.messages


async def due_now(tid) -> None:
    await rows(tid, "update jobs set run_at=now() where status='queued' returning id")


async def test_a_temporary_failure_is_retried_until_it_goes_through(inbound, acme, mail_settings, smtp_url):
    await mail_settings()
    async with FakeSmtp(rcpt="451 try later").running() as server:
        smtp_url(f"smtp://127.0.0.1:{server.port}?tls=off")
        a = await inbound("Is shipping free?", "later@example.com")
        await worker.run_pending()
        row = await outbox(acme, a["conversation_id"])
        assert row["status"] == "queued" and "451" in row["error"] and row["sent_at"] is None
        server.rcpt = "250 ok"
        await due_now(acme)
        await worker.run_pending()
    row = await outbox(acme, a["conversation_id"])
    assert (row["status"], row["attempts"], row["error"]) == ("sent", 2, None) and len(server.messages) == 1


async def test_a_refused_address_fails_for_good_with_the_reason(inbound, acme, mail_settings, smtp_url):
    await mail_settings()
    async with FakeSmtp(rcpt="550 no such user").running() as server:
        smtp_url(f"smtp://127.0.0.1:{server.port}?tls=off")
        a = await inbound("Is shipping free?", "gone@example.com")
        await worker.run_pending()
    row = await outbox(acme, a["conversation_id"])
    assert row["status"] == "failed" and "no such user" in row["error"] and row["sent_at"] is None


async def test_mail_and_password_never_travel_without_tls(inbound, acme, mail_settings, smtp_url):
    await mail_settings()
    async with FakeSmtp().running() as server:  # offers no STARTTLS
        smtp_url(f"smtp://user:hunter2@127.0.0.1:{server.port}")
        a = await inbound("Is shipping free?", "clear@example.com")
        await worker.run_pending()
    row = await outbox(acme, a["conversation_id"])
    assert row["status"] == "queued" and "TLS" in row["error"].upper()
    assert not server.messages and not any("AUTH" in line.upper() for line in server.lines)
    assert "hunter2" not in row["error"]


# ---------------------------------------------------------------- settings

async def test_email_settings_need_an_admin_and_a_real_address(client, mail_settings):
    s = await mail_settings()
    assert s["from_address"] == SUPPORT and s["inbound_url"].endswith("/v1/email/inbound/acme")
    assert (await client.put("/api/settings/email", json={"from_address": "not an address"})).status_code == 422
    async with http() as c:
        await c.post("/api/auth/login", json={"email": "builder@acme.test", "password": "cairn-demo"})
        assert (await c.get("/api/settings/email")).status_code == 200
        assert (await c.put("/api/settings/email", json={"from_address": SUPPORT})).status_code == 403
        assert (await c.post("/api/settings/email/dkim", json={})).status_code == 403


async def test_the_dkim_key_is_stored_sealed_and_only_replaced_on_request(client, acme, mail_settings):
    await mail_settings()
    a = (await client.post("/api/settings/email/dkim", json={})).json()
    b = (await client.post("/api/settings/email/dkim", json={})).json()
    assert a["record"] == b["record"], "asking again shows the same record"
    c = (await client.post("/api/settings/email/dkim", json={"rotate": True})).json()
    assert c["record"]["value"] != a["record"]["value"] and c["selector"] != a["selector"]
    stored = await one(acme, "select * from tenant_secrets where name='dkim'")
    assert b"PRIVATE KEY" not in bytes(stored["ciphertext"])
    assert "PRIVATE" not in (await client.get("/api/settings/email")).text


async def test_a_dkim_key_needs_an_address_first(client, acme):
    assert (await client.post("/api/settings/email/dkim", json={})).status_code == 409
