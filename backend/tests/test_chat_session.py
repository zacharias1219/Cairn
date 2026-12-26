"""The web chat edge: who a session belongs to, and how a browser proves it."""

import asyncio
import contextlib
import json
import socket
import time

import pytest
import uvicorn
import websockets

from cairn.api.app import app
from cairn.jobs import worker
from cairn.security.crypto import identity_signature

from .helpers import one, rows
from .test_access import http

MAYA, SAM = "maya.chen@example.com", "sam.patel@example.com"


@pytest.fixture
async def shop(acme):
    return await one(acme, "select widget_key as key, identity_secret as secret from tenants where id=%s", (acme,))


def signed(shop, email: str, issued_at: int | None = None) -> dict:
    at = int(time.time()) if issued_at is None else issued_at
    return {"email": email, "issued_at": at, "signature": identity_signature(shop["secret"], email, at)}


async def open_session(shop, token: str | None = None, customer: dict | None = None) -> dict:
    async with http() as c:
        r = await c.post("/v1/chat/sessions", json={"key": shop["key"], "session_token": token, "customer": customer})
    assert r.status_code == 200, r.text
    return r.json()


async def say_http(shop, token: str, text: str) -> int:
    async with http() as c:
        return (await c.post("/v1/chat/messages", json={"key": shop["key"], "token": token, "content": text})).status_code


@pytest.fixture
async def ws_url(acme):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, port=port, lifespan="off", log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 - uvicorn offers no event to wait on
        await asyncio.sleep(0.02)
    yield f"ws://127.0.0.1:{port}/v1/chat/ws"
    server.should_exit = True
    await task


@contextlib.asynccontextmanager
async def chat(ws_url, key, token):
    async with websockets.connect(ws_url) as ws:
        await ws.send(json.dumps({"type": "auth", "key": key, "token": token}))
        yield ws


# ------------------------------------------------------------ whose session

async def test_reloading_the_page_resumes_the_same_conversation(shop, sandbox):
    s = await open_session(shop, customer=signed(shop, MAYA))
    assert await say_http(shop, s["session_token"], "Is shipping free?") == 200
    again = await open_session(shop, s["session_token"], signed(shop, MAYA, int(time.time()) - 60))
    assert again["resumed"] and again["conversation_id"] == s["conversation_id"] and len(again["messages"]) == 2


@pytest.mark.parametrize("next_person", ["someone else", "nobody", "a forged signature"])
async def test_a_shared_browser_never_shows_the_previous_persons_chat(shop, sandbox, next_person):
    s = await open_session(shop, customer=signed(shop, MAYA))
    await say_http(shop, s["session_token"], "Where is order A1002?")
    customer = {"someone else": signed(shop, SAM), "nobody": None,
                "a forged signature": {**signed(shop, MAYA), "signature": "0" * 64}}[next_person]
    after = await open_session(shop, s["session_token"], customer)
    assert not after["resumed"] and after["messages"] == []
    assert after["conversation_id"] != s["conversation_id"]
    assert await say_http(shop, s["session_token"], "refund it") == 401, "the old token is dead"


async def test_signing_in_does_not_adopt_an_anonymous_chat(shop, sandbox):
    s = await open_session(shop)
    await say_http(shop, s["session_token"], "Is shipping free?")
    assert (await open_session(shop, s["session_token"]))["resumed"]
    after = await open_session(shop, s["session_token"], signed(shop, MAYA))
    assert not after["resumed"] and after["verified"]


# ------------------------------------------------------ identity signatures

async def test_an_identity_signature_expires(shop):
    now = int(time.time())
    assert (await open_session(shop, customer=signed(shop, MAYA)))["identity"] == "verified"
    old = await open_session(shop, customer=signed(shop, MAYA, now - 13 * 3600))
    assert (old["identity"], old["verified"]) == ("expired", False)
    future = await open_session(shop, customer=signed(shop, MAYA, now + 3600))
    assert not future["verified"]


async def test_the_issue_time_is_covered_by_the_signature(shop):
    c = signed(shop, MAYA, int(time.time()) - 13 * 3600)
    s = await open_session(shop, customer={**c, "issued_at": int(time.time())})
    assert (s["identity"], s["verified"]) == ("invalid", False)
    s = await open_session(shop, customer={"email": MAYA, "signature": c["signature"]})
    assert (s["identity"], s["verified"]) == ("invalid", False)


def test_the_signature_matches_the_documented_recipe():
    # From the README snippet: HMAC-SHA256 of "<issued_at>:<email>" with the identity secret, in hex.
    # printf '1700000000:maya.chen@example.com' | openssl dgst -sha256 -hmac s3cret
    assert identity_signature("s3cret", "Maya.Chen@example.com", 1700000000) == (
        "3ee470164c5b7a10be16ec6cf23b60be5f9e5a50e4c6275539e73264bd0b6964")


# --------------------------------------------------------------- websocket

async def test_the_token_travels_in_the_first_message_not_the_url(shop, ws_url, sandbox):
    s = await open_session(shop)
    async with chat(ws_url, shop["key"], s["session_token"]) as ws:
        assert json.loads(await ws.recv())["type"] == "ready"
        await ws.send(json.dumps({"type": "message", "content": "Is shipping free?"}))
        async with asyncio.timeout(10):
            while (e := json.loads(await ws.recv()))["type"] != "reply.done":
                pass
        assert e["text"]


async def test_a_token_in_the_url_is_not_accepted(shop, ws_url):
    s = await open_session(shop)
    async with websockets.connect(f"{ws_url}?key={shop['key']}&token={s['session_token']}") as ws:
        await ws.send(json.dumps({"type": "message", "content": "hello"}))
        with pytest.raises(websockets.ConnectionClosed) as e:
            await ws.recv()
    assert e.value.rcvd.code == 4401


@pytest.mark.parametrize("frame", ['{"type":"auth","key":"nope","token":"x"}', "not json", "[]"])
async def test_a_bad_first_frame_closes_the_socket(ws_url, frame):
    async with websockets.connect(ws_url) as ws:
        await ws.send(frame)
        with pytest.raises(websockets.ConnectionClosed) as e:
            await ws.recv()
    assert e.value.rcvd.code == 4401


async def test_odd_frames_do_not_end_the_chat(shop, ws_url):
    s = await open_session(shop)
    async with chat(ws_url, shop["key"], s["session_token"]) as ws:
        await ws.recv()
        for frame in ("not json", "[]", '{"type":"feedback","value":"lots"}', '{"type":"what"}'):
            await ws.send(frame)
        await ws.send('{"type":"ping"}')
        async with asyncio.timeout(5):
            while json.loads(await ws.recv())["type"] != "pong":
                pass


async def test_pressing_end_many_times_closes_once(shop, acme, ws_url):
    s = await open_session(shop)
    async with chat(ws_url, shop["key"], s["session_token"]) as a, chat(ws_url, shop["key"], s["session_token"]) as b:
        await a.recv()
        await b.recv()
        for ws in (a, b) * 10:
            await ws.send('{"type":"end"}')
        for ws in (a, b):
            for _ in range(10):
                assert json.loads(await ws.recv())["type"] == "ended"
    jobs = await rows(acme, "select id from jobs where kind='close_conversation' and payload->>'conversation_id'=%s",
                      (s["conversation_id"],))
    assert len(jobs) == 1
    await worker.run_pending()
    conv = await one(acme, "select ended_at from conversations where id=%s", (s["conversation_id"],))
    assert conv["ended_at"]


# -------------------------------------------------------------- one script tag

async def test_the_demo_store_embeds_the_chat_with_a_single_tag(shop):
    async with http() as c:
        page = (await c.get("/demo/acme")).text
        assert page.count("<script") == 1
        assert f'data-key="{shop["key"]}"' in page and "data-signature" not in page
        page = (await c.get("/demo/acme", params={"as": MAYA})).text
    assert page.count("<script") == 1 and f'data-email="{MAYA}"' in page
    assert shop["secret"] not in page


async def test_an_admin_can_read_and_rotate_the_identity_secret(client, globex):
    async with http() as c:
        assert (await c.post("/api/auth/login", json={"email": "admin@globex.test", "password": "cairn-demo"})).is_success
        before = (await c.get("/api/settings/identity")).json()["secret"]
        key = (await c.get("/api/settings")).json()["tenant"]["widget_key"]
        shop = {"key": key, "secret": before}
        assert (await open_session(shop, customer=signed(shop, MAYA)))["verified"]
        after = (await c.post("/api/settings/identity/rotate")).json()["secret"]
        assert after != before
        assert (await open_session(shop, customer=signed(shop, MAYA)))["identity"] == "invalid"
        assert (await open_session(shop, customer=signed({"secret": after}, MAYA)))["verified"]
    async with http() as c:
        await c.post("/api/auth/login", json={"email": "builder@globex.test", "password": "cairn-demo"})
        assert (await c.get("/api/settings/identity")).status_code == 403
        assert before not in (await c.get("/api/settings")).text
