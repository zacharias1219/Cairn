"""What is safe to expose: demo features, production settings, headers and limits."""

import json
import secrets

import pytest

from cairn import cli
from cairn.api import edge
from cairn.config import ConfigError, Settings, get_settings
from cairn.tenancy import provision, provision_demo

from .helpers import one
from .test_access import PASSWORD, http, make_key, sign_in


@pytest.fixture
async def real_company():
    """A company set up the way `cairn tenant create` does it."""
    slug = f"real-{secrets.token_hex(4)}"
    return await provision("Real Company", slug), slug


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setattr(get_settings(), "env", "production")


# -------------------------------------------------------------- demo only

async def test_the_demo_store_exists_for_demo_companies_only(acme, real_company):
    async with http() as c:
        assert (await c.get("/demo/acme")).status_code == 200
        r = await c.get(f"/demo/{real_company[1]}")
    assert r.status_code == 404 and "data-key" not in r.text


async def test_the_sandbox_commerce_server_needs_a_demo_companys_key(client):
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    async with http() as c:
        assert (await c.post("/sandbox/mcp/commerce", json=call)).status_code == 401
    async with http(await make_key(client, "read")) as c:
        assert (await c.post("/sandbox/mcp/commerce", json=call)).status_code == 403
    async with http(await make_key(client, "write")) as c:
        r = await c.post("/sandbox/mcp/commerce", json=call)
        assert r.status_code == 200 and r.json()["result"]["tools"]


async def test_a_real_companys_key_does_not_open_the_sandbox(real_company):
    from cairn.tenancy import add_user

    tid, slug = real_company
    await add_user(tid, f"admin@{slug}.test", "A", PASSWORD, "admin")
    async with http() as c:
        await sign_in(c, f"admin@{slug}.test")
        r = await c.post("/sandbox/mcp/commerce", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 404


async def test_a_real_company_starts_with_rules_and_its_own_name_but_no_demo_people(real_company):
    tid, _ = real_company
    assert (await one(tid, "select count(*) as n from users"))["n"] == 0
    assert (await one(tid, "select count(*) as n from rules where status='published'"))["n"] > 0
    cfg = (await one(tid, "select config from agent_configs where status='published'"))["config"]
    assert cfg["brand"]["name"] == "Real Company" and "acme" not in json.dumps(cfg).lower()


async def test_demo_data_is_refused_in_production(production):
    with pytest.raises(ConfigError):
        await provision_demo("acme")


async def test_seeding_never_turns_a_real_company_into_a_demo(real_company):
    with pytest.raises(ConfigError):
        await provision_demo(real_company[1])
    assert not (await one(real_company[0], "select is_demo from tenants"))["is_demo"]


def test_unattended_seeding_needs_the_flag(monkeypatch, capsys):
    monkeypatch.setattr(get_settings(), "seed_demo", False)
    cli.main(["seed", "--if-enabled"])
    assert "CAIRN_SEED_DEMO" in capsys.readouterr().out


# ------------------------------------------------------- production settings

async def test_session_cookies_are_secure_in_production(client, production):
    async with http() as c:
        r = await sign_in(c, "admin@acme.test", "cairn-demo")
    cookie = r.headers["set-cookie"].lower()
    assert "secure" in cookie and "httponly" in cookie and "samesite=lax" in cookie


async def test_session_cookies_work_over_http_in_development(client):
    async with http() as c:
        r = await sign_in(c, "admin@acme.test", "cairn-demo")
    assert "secure" not in r.headers["set-cookie"].lower()


def test_production_cannot_turn_secure_cookies_off():
    assert Settings(env="production", cookie_secure=False).secure_cookies


# --------------------------------------------------------- headers and size

async def test_every_answer_carries_the_safe_headers(client):
    for path in ("/healthz", "/api/settings", "/demo/acme", "/api/nothing-here"):
        h = (await client.get(path)).headers
        assert h["x-content-type-options"] == "nosniff", path
        assert "frame-ancestors 'none'" in h["content-security-policy"], path
    assert (await client.get("/api/settings")).headers["cache-control"] == "no-store"
    assert (await client.get("/widget.js")).headers["cache-control"].startswith("public")


async def test_the_demo_page_runs_no_inline_script(client):
    r = await client.get("/demo/acme")
    policy = dict(p.strip().split(" ", 1) for p in r.headers["content-security-policy"].split(";") if p.strip())
    assert policy["script-src"] == "'self'"
    assert "<script>" not in r.text and "onclick" not in r.text


async def test_a_huge_request_is_refused(client):
    big = b'{"name":"' + b"x" * edge.MAX_BODY + b'"}'
    assert (await client.post("/api/api-keys", content=big)).status_code == 413

    async def chunks():
        for _ in range(edge.MAX_BODY // 65536 + 2):
            yield b"x" * 65536

    assert (await client.post("/api/api-keys", content=chunks())).status_code == 413
    assert (await client.post("/v1/email/inbound/acme", content=chunks())).status_code == 401, "email may be larger"
