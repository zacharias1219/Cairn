"""Who may do what in the console API: key scopes, live roles, sessions."""

import contextlib
import secrets
import uuid

import httpx
import pytest

from cairn.api.app import app
from cairn.tenancy import add_user

from .helpers import new_conversation, one, say

PASSWORD = "a-long-test-password"


@contextlib.asynccontextmanager
async def http(headers: dict | None = None):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers) as c:
        yield c


async def sign_in(c: httpx.AsyncClient, email: str, password: str = PASSWORD) -> httpx.Response:
    return await c.post("/api/auth/login", json={"email": email, "password": password})


async def make_key(client, *scopes: str) -> dict:
    r = await client.post("/api/api-keys", json={"name": "test", "scopes": list(scopes)})
    assert r.status_code == 200, r.text
    return {"authorization": f"Bearer {r.json()['key']}"}


async def new_user(tid, role: str) -> tuple[uuid.UUID, str]:
    email = f"{role}-{secrets.token_hex(4)}@acme.test"
    return await add_user(tid, email, "Test Person", PASSWORD, role), email


async def pending_refund(tid, sandbox) -> str:
    """A $249 refund waiting for a person."""
    order = next(o for o in sandbox.orders.values() if o["customer_email"].startswith("sam"))
    cid = await new_conversation(tid, order["customer_email"])
    await say(tid, cid, f"I want a refund for order {order['order_id']}", order["customer_email"])
    res = await say(tid, cid, "yes", order["customer_email"])
    assert res.approval, res.reply
    return res.approval["call_id"]


CONSOLE_READS = ["/api/customers", "/api/conversations", "/api/audit/export", "/api/settings", "/api/approvals",
                 "/api/overview", "/api/knowledge", "/api/rules", "/api/tools", "/api/auth/me"]


@pytest.mark.parametrize("scope", ["email:inbound", "chat"])
async def test_a_channel_key_reads_nothing_in_the_console(client, scope):
    headers = await make_key(client, scope)
    async with http(headers) as c:
        for path in CONSOLE_READS:
            assert (await c.get(path)).status_code == 403, path


async def test_a_narrow_read_key_opens_its_own_area_only(client):
    async with http(await make_key(client, "conversations:read")) as c:
        assert (await c.get("/api/conversations")).status_code == 200
        for path in CONSOLE_READS:
            if path != "/api/conversations":
                assert (await c.get(path)).status_code == 403, path
    async with http(await make_key(client, "audit:read")) as c:
        assert (await c.get("/api/audit/export")).status_code == 200
        assert (await c.get("/api/conversations")).status_code == 403


async def test_a_narrow_key_does_not_reach_admin_only_reads(client, acme):
    cust = (await one(acme, "insert into customers (tenant_id, email) values (%s,%s) returning id",
                      (acme, f"{secrets.token_hex(4)}@example.com")))["id"]
    async with http(await make_key(client, "customers:read")) as c:
        assert (await c.get(f"/api/customers/{cust}")).status_code == 200
        assert (await c.get(f"/api/customers/{cust}/export")).status_code == 403


async def test_a_read_key_cannot_write(client):
    async with http(await make_key(client, "read")) as c:
        assert (await c.get("/api/conversations")).status_code == 200
        assert (await c.patch("/api/settings", json={"retention_days": 30})).status_code == 403


async def test_an_unknown_scope_is_refused_not_replaced(client):
    r = await client.post("/api/api-keys", json={"name": "x", "scopes": ["everything"]})
    assert r.status_code == 422


@pytest.mark.parametrize("scope", ["write", "admin"])
async def test_no_api_key_can_approve_an_action(client, acme, sandbox, scope):
    call = await pending_refund(acme, sandbox)
    async with http(await make_key(client, scope)) as c:
        r = await c.post(f"/api/approvals/{call}", json={"approve": True})
    assert r.status_code == 403
    assert (await one(acme, "select status from tool_calls where id=%s", (call,)))["status"] == "pending_approval"


async def test_an_admin_key_cannot_mint_people_or_keys(client):
    async with http(await make_key(client, "admin")) as c:
        r = await c.post("/api/users", json={"email": "x@acme.test", "name": "X", "role": "admin", "password": PASSWORD})
        assert r.status_code == 403
        assert (await c.post("/api/api-keys", json={"name": "y", "scopes": ["admin"]})).status_code == 403


async def test_a_demotion_takes_effect_on_the_next_request(client, acme):
    uid, email = await new_user(acme, "admin")
    async with http() as c:
        assert (await sign_in(c, email)).status_code == 200
        assert (await c.patch("/api/settings", json={"retention_days": 365})).status_code == 200
        assert (await client.patch(f"/api/users/{uid}", json={"role": "viewer"})).status_code == 200
        assert (await c.patch("/api/settings", json={"retention_days": 365})).status_code == 403
        assert (await c.get("/api/auth/me")).json()["role"] == "viewer"


async def test_a_removed_person_is_signed_out_at_once(client, acme):
    uid, email = await new_user(acme, "builder")
    async with http() as c:
        await sign_in(c, email)
        assert (await c.get("/api/auth/me")).status_code == 200
        assert (await client.delete(f"/api/users/{uid}")).status_code == 200
        assert (await c.get("/api/auth/me")).status_code == 401
        assert (await sign_in(c, email)).status_code == 401


async def test_nobody_can_remove_themselves(client):
    me = (await client.get("/api/auth/me")).json()["user"]["id"]
    assert (await client.delete(f"/api/users/{me}")).status_code == 409


async def test_changing_a_password_ends_every_other_session(client, acme):
    _, email = await new_user(acme, "viewer")
    async with http() as laptop, http() as stolen:
        await sign_in(laptop, email)
        await sign_in(stolen, email)
        wrong = await laptop.post("/api/auth/password", json={"current": "not-it-at-all", "new": "another-long-one"})
        assert wrong.status_code == 403
        r = await laptop.post("/api/auth/password", json={"current": PASSWORD, "new": "another-long-one"})
        assert r.status_code == 200
        assert (await laptop.get("/api/auth/me")).status_code == 200, "the person who changed it stays signed in"
        assert (await stolen.get("/api/auth/me")).status_code == 401
        assert (await sign_in(stolen, email)).status_code == 401
        assert (await sign_in(stolen, email, "another-long-one")).status_code == 200


async def test_the_same_email_twice_is_a_clear_conflict(client, acme):
    _, email = await new_user(acme, "viewer")
    r = await client.post("/api/users", json={"email": email.upper(), "name": "X", "role": "viewer", "password": PASSWORD})
    assert r.status_code == 409


async def test_a_person_in_another_company_cannot_be_changed(client, globex):
    uid, _ = await new_user(globex, "viewer")
    assert (await client.patch(f"/api/users/{uid}", json={"role": "admin"})).status_code == 404
    assert (await client.delete(f"/api/users/{uid}")).status_code == 404


async def test_a_company_cannot_change_its_own_plan(client, acme):
    """The plan sets what a resolution costs; only the operator changes it (cairn tenant plan)."""
    r = await client.patch("/api/settings", json={"plan": "scale"})
    assert r.status_code == 422, r.text
    assert (await one(acme, "select plan from tenants where id=%s", (acme,)))["plan"] == "growth"
