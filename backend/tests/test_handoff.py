"""Handing a conversation to the help desk: what is sent, to whom, and an honest status."""

import hashlib
import hmac
import json

import httpx
import pytest

from cairn.jobs import worker
from cairn.security import outbound

from .helpers import new_conversation, one, rows, say
from .test_access import http


@pytest.fixture
def desk(monkeypatch):
    """The outside world: set .status to choose how it answers; .requests is what it saw."""
    class Desk:
        status, requests = 200, []

    d = Desk()
    d.requests = []

    async def resolve(host, port):
        return [host] if host[0].isdigit() else ["10.0.0.1"] if host.endswith(".internal") else ["93.184.215.14"]

    def answer(request):
        d.requests.append(request)
        return httpx.Response(d.status, json={"ticket": {"id": 4711}})

    monkeypatch.setattr(outbound, "resolve", resolve)
    monkeypatch.setattr(outbound, "wire", lambda: httpx.MockTransport(answer))
    return d


@pytest.fixture
async def configure(client):
    async def put(expect: int = 200, **body):
        r = await client.put("/api/settings/handoff", json=body)
        assert r.status_code == expect, r.text
        return r.json()
    yield put
    await put(type="none")


async def escalated(tid) -> dict:
    cid = await new_conversation(tid, "maya.chen@example.com")
    await say(tid, cid, "I want to talk to a human please", "maya.chen@example.com")
    await worker.run_pending()
    return await handoff(tid, cid)


async def handoff(tid, cid) -> dict:
    return await one(tid, "select * from handoffs where conversation_id=%s", (cid,))


async def try_again_now(tid) -> None:
    await rows(tid, "update jobs set run_at=now() where status='queued' returning id")
    await worker.run_pending()


async def test_with_nothing_configured_the_status_says_so(acme, sandbox, desk, configure):
    await configure(type="none")
    h = await escalated(acme)
    assert h["delivery_status"] == "not configured" and not desk.requests


async def test_a_webhook_gets_the_transcript_signed(acme, sandbox, desk, configure):
    secret = (await configure(type="webhook", url="https://desk.example.com/cairn"))["signing_secret"]
    h = await escalated(acme)
    assert h["delivery_status"] == "delivered" and h["delivered_at"] and h["error"] is None
    [r] = desk.requests
    body = json.loads(r.content)
    assert body["reason_code"] == h["reason_code"] and body["conversation_id"] == str(h["conversation_id"])
    assert body["customer"]["email"] == "maya.chen@example.com"
    assert "human" in body["transcript"][0]["content"]
    # Exactly what a receiver does: HMAC-SHA256 over "<t>.<raw body>".
    t, v1 = (part.split("=", 1)[1] for part in r.headers["x-cairn-signature"].split(","))
    assert hmac.compare_digest(v1, hmac.new(secret.encode(), f"{t}.".encode() + r.content, hashlib.sha256).hexdigest())
    assert r.headers["idempotency-key"] == str(h["id"])


async def test_a_failing_help_desk_is_never_recorded_as_delivered(acme, sandbox, desk, configure):
    await configure(type="webhook", url="https://desk.example.com/cairn")
    desk.status = 500
    h = await escalated(acme)
    assert (h["delivery_status"], h["error"]) == ("queued", "HTTP 500")
    desk.status = 204
    await try_again_now(acme)
    h = await handoff(acme, h["conversation_id"])
    assert (h["delivery_status"], h["attempts"], h["error"]) == ("delivered", 2, None)


async def test_it_gives_up_and_says_failed(acme, sandbox, desk, configure):
    await configure(type="webhook", url="https://desk.example.com/cairn")
    desk.status = 404
    h = await escalated(acme)
    for _ in range(10):
        await try_again_now(acme)
    h = await handoff(acme, h["conversation_id"])
    assert h["delivery_status"] == "failed" and h["error"] == "HTTP 404" and len(desk.requests) == h["attempts"] < 10


async def test_a_zendesk_ticket_is_opened_with_the_sealed_token(acme, sandbox, desk, configure, client):
    s = await configure(type="zendesk", subdomain="acme", token="zd-oauth-token")
    assert s["has_token"] and "zd-oauth-token" not in json.dumps(s)
    desk.status = 201
    h = await escalated(acme)
    assert (h["delivery_status"], h["external_ref"]) == ("delivered", "https://acme.zendesk.com/agent/tickets/4711")
    [r] = desk.requests
    assert r.headers["host"] == "acme.zendesk.com" and r.url.path == "/api/v2/tickets"
    assert r.headers["authorization"] == "Bearer zd-oauth-token" and r.headers["idempotency-key"] == str(h["id"])
    ticket = json.loads(r.content)["ticket"]
    assert ticket["comment"]["public"] is False, "the transcript is a note for the team, not mail to the customer"
    assert ticket["requester"]["email"] == "maya.chen@example.com" and ticket["external_id"] == str(h["conversation_id"])
    assert "human" in ticket["comment"]["body"]
    assert "zd-oauth-token" not in (await client.get("/api/settings/handoff")).text
    stored = await one(acme, "select ciphertext from tenant_secrets where name='handoff'")
    assert b"zd-oauth-token" not in bytes(stored["ciphertext"])


async def test_a_stored_token_is_never_reused_for_another_account(desk, configure):
    await configure(type="zendesk", subdomain="acme", token="zd-oauth-token")
    await configure(type="zendesk", subdomain="acme")
    await configure(422, type="zendesk", subdomain="someone-else")


async def test_the_signing_secret_is_shown_once_and_kept_for_the_same_url(desk, configure, client):
    first = await configure(type="webhook", url="https://desk.example.com/cairn")
    assert first["signing_secret"]
    assert "signing_secret" not in await configure(type="webhook", url="https://desk.example.com/cairn")
    assert first["signing_secret"] not in (await client.get("/api/settings/handoff")).text
    assert (await configure(type="webhook", url="https://desk.example.com/cairn", rotate_secret=True))["signing_secret"]


@pytest.mark.parametrize("url", ["http://desk.example.com/", "https://desk.internal/", "https://127.0.0.1/", "nonsense"])
async def test_a_webhook_cannot_point_inside_our_network(desk, configure, url):
    await configure(422, type="webhook", url=url)


async def test_only_an_admin_chooses_where_transcripts_go(acme):
    async with http() as c:
        await c.post("/api/auth/login", json={"email": "builder@acme.test", "password": "cairn-demo"})
        assert (await c.get("/api/settings/handoff")).status_code == 200
        r = await c.put("/api/settings/handoff", json={"type": "webhook", "url": "https://evil.example/"})
        assert r.status_code == 403
