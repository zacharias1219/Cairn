"""Requests to addresses a tenant typed in must not reach our own network."""

import httpx
import pytest

from cairn.config import get_settings
from cairn.security import outbound


@pytest.fixture
def network(monkeypatch):
    """Pretend DNS and pretend internet: records what would have been connected to."""
    dns, seen = {}, []

    async def resolve(host, port):
        return dns.get(host, ["93.184.215.14"])

    def answer(request):
        seen.append(request)
        return httpx.Response(302, headers={"location": "https://169.254.169.254/"})

    monkeypatch.setattr(outbound, "resolve", resolve)
    monkeypatch.setattr(outbound, "wire", lambda: httpx.MockTransport(answer))
    return dns, seen


@pytest.mark.parametrize("url", [
    "http://example.com/hook", "ftp://example.com/", "https://127.0.0.1/", "https://[::1]/", "https://10.0.0.8/",
    "https://169.254.169.254/latest/meta-data", "https://[::ffff:10.0.0.8]/", "https://[64:ff9b::a00:8]/",
    "https://[2002:a00:8::]/", "https://100.64.1.1/", "https://0.0.0.0/", "https://224.0.0.1/", "https://user:pw@example.com/",
])
async def test_unsafe_addresses_are_refused(url):
    with pytest.raises(outbound.Refused):
        await outbound.check(url)
    async with outbound.client() as c:
        with pytest.raises(outbound.Refused):
            await c.get(url)


async def test_a_name_that_resolves_inside_is_refused_even_if_one_address_is_public(network):
    dns, seen = network
    dns["sneaky.example"] = ["93.184.215.14", "192.168.0.1"]
    async with outbound.client() as c:
        with pytest.raises(outbound.Refused):
            await c.get("https://sneaky.example/")
    assert not seen


async def test_the_checked_address_is_the_one_connected_to(network):
    """DNS that answers differently the second time cannot swap the target."""
    _, seen = network
    async with outbound.client() as c:
        r = await c.post("https://hooks.example.com/x?y=1", json={})
    [req] = seen
    assert req.url.host == "93.184.215.14" and req.url.path == "/x"
    assert req.headers["host"] == "hooks.example.com" and req.extensions["sni_hostname"] == "hooks.example.com"
    assert r.status_code == 302, "redirects are not followed"


async def test_an_operator_can_allow_an_internal_host(network, monkeypatch):
    dns, seen = network
    dns["tools.internal"] = ["10.0.0.8"]
    monkeypatch.setattr(get_settings(), "outbound_allow_hosts", "tools.internal, other.internal")
    async with outbound.client() as c:
        await c.get("http://tools.internal:8080/")
        with pytest.raises(outbound.Refused):
            await c.get("http://10.0.0.8:8080/")
    assert len(seen) == 1
