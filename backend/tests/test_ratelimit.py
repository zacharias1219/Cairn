"""Abuse limits at the outside edge."""

import asyncio
import secrets
import statistics
import time

import pytest

from cairn.security import ratelimit

from .helpers import one
from .test_access import http, make_key, new_user, sign_in


async def widget_key(tid) -> str:
    return (await one(tid, "select widget_key from tenants where id=%s", (tid,)))["widget_key"]


async def test_guessing_one_account_is_stopped_even_with_the_right_password(client, acme):
    _, email = await new_user(acme, "viewer")
    _, other = await new_user(acme, "viewer")
    async with http() as c:
        codes = [(await sign_in(c, email, "wrong-password")).status_code for _ in range(ratelimit.LOGIN_ACCOUNT.burst)]
        assert set(codes) == {401}
        r = await sign_in(c, email)
        assert r.status_code == 429
        assert int(r.headers["retry-after"]) >= 1
        assert (await sign_in(c, other)).status_code == 200, "someone else is not locked out"


async def test_guesses_sent_all_at_once_do_not_slip_past_the_limit(client, acme):
    _, email = await new_user(acme, "viewer")
    async with http() as c:
        rs = await asyncio.gather(*(sign_in(c, email, "wrong-password") for _ in range(ratelimit.LOGIN_ACCOUNT.burst * 2)))
    assert sum(r.status_code == 401 for r in rs) == ratelimit.LOGIN_ACCOUNT.burst


async def test_trying_many_accounts_from_one_address_is_stopped(client):
    async with http() as c:
        codes = [(await sign_in(c, f"{secrets.token_hex(6)}@nowhere.test", "x")).status_code
                 for _ in range(ratelimit.LOGIN_IP.burst + 1)]
    assert codes[-1] == 429 and codes[0] == 401


async def test_signing_in_correctly_never_uses_up_the_limit(client, acme):
    _, email = await new_user(acme, "viewer")
    async with http() as c:
        for _ in range(ratelimit.LOGIN_ACCOUNT.burst + 2):
            assert (await sign_in(c, email)).status_code == 200


async def test_an_unknown_account_takes_as_long_as_a_known_one(client, acme):
    _, email = await new_user(acme, "viewer")

    async def median(address):
        took = []
        for _ in range(4):
            t = time.perf_counter()
            async with http() as c:
                assert (await sign_in(c, address, "wrong-password")).status_code == 401
            took.append(time.perf_counter() - t)
        return statistics.median(took)

    assert await median("nobody@nowhere.test") > 0.4 * await median(email)


async def test_chat_sessions_are_limited_per_address(client, acme):
    key = await widget_key(acme)
    async with http() as c:
        for _ in range(ratelimit.CHAT_SESSION_IP.burst):
            ratelimit.take(ratelimit.CHAT_SESSION_IP, "127.0.0.1")
        r = await c.post("/v1/chat/sessions", json={"key": key})
    assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1


async def test_chat_messages_are_limited_per_session(client, acme, sandbox):
    key = await widget_key(acme)
    async with http() as c:
        a, b = [(await c.post("/v1/chat/sessions", json={"key": key})).json() for _ in range(2)]

        async def send(s):
            return await c.post("/v1/chat/messages", json={"key": key, "token": s["session_token"], "content": "hello"})

        assert (await send(a)).status_code == 200
        while not ratelimit.take(ratelimit.CHAT_MESSAGE, a["conversation_id"]):
            pass
        assert (await send(a)).status_code == 429
        assert (await send(b)).status_code == 200


async def test_inbound_email_is_limited_per_company(client, acme):
    async with http(await make_key(client, "email:inbound")) as c:
        c.headers["x-cairn-key"] = c.headers.pop("authorization").removeprefix("Bearer ")
        for _ in range(ratelimit.INBOUND.burst):
            ratelimit.take(ratelimit.INBOUND, str(acme))
        r = await c.post("/v1/email/inbound/acme", content=b"From: a@example.com\r\n\r\nhi")
    assert r.status_code == 429 and "retry-after" in r.headers


def test_a_limit_refills_over_time():
    limit, now = ratelimit.Limit("t", 2, 60), 1000.0
    assert ratelimit.take(limit, "k", now) == ratelimit.take(limit, "k", now) == 0
    assert ratelimit.take(limit, "k", now) == pytest.approx(30)
    assert ratelimit.take(limit, "k", now + 30) == 0
