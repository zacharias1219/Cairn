"""HTTP requests to addresses a tenant typed in (webhooks, help desks, tool servers).

Such a request must not become a way into our own network, so it goes out over
https, to a host whose every address is public, and never follows a redirect.
The address that was checked is the one connected to, so DNS cannot change its
answer in between. An operator can allow named internal hosts, over http or
https, with CAIRN_OUTBOUND_ALLOW_HOSTS.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket

import httpx

from cairn.config import get_settings


class Refused(httpx.TransportError):
    """The address is not one we send tenant traffic to."""


async def resolve(host: str, port: int) -> list[str]:
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:
        raise httpx.ConnectError(f"cannot resolve {host}") from e
    return [info[4][0] for info in found]


def wire() -> httpx.AsyncBaseTransport:
    return httpx.AsyncHTTPTransport()


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:
        # IPv6 forms that carry an IPv4 address are only as public as the address inside.
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo and ip.teredo[1]) or (
            ipaddress.ip_address(int(ip) & 0xFFFFFFFF) if ip in _NAT64 else None)
        if inner:
            ip = inner
    return ip.is_global and not ip.is_multicast


async def check(url: str | httpx.URL) -> str:
    """The address to connect to for this URL. Raises ``Refused`` when it is not allowed."""
    try:
        u = httpx.URL(url)
    except (httpx.InvalidURL, TypeError) as e:
        raise Refused("not a valid URL") from e
    allowed = {h.strip().lower() for h in get_settings().outbound_allow_hosts.split(",") if h.strip()}
    trusted = u.host.lower() in allowed
    if not u.host or u.scheme not in (("https", "http") if trusted else ("https",)):
        raise Refused("the address must start with https://")
    if u.userinfo:
        raise Refused("put no user name or password in the address")
    addresses = await resolve(u.host, u.port or (443 if u.scheme == "https" else 80))
    if not addresses or not (trusted or all(map(_is_public, addresses))):
        raise Refused(f"{u.host} is not a public address")
    return addresses[0]


class _Guarded(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.inner = wire()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host, address = request.url.host, await check(request.url)
        # The Host header is already set; TLS still names and verifies the original host.
        request.extensions = {**request.extensions, "sni_hostname": host}
        request.url = request.url.copy_with(host=address)
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self.inner.aclose()


def client(timeout: float = 10) -> httpx.AsyncClient:
    # trust_env=False: a proxy from the environment would connect for us, past the check.
    return httpx.AsyncClient(transport=_Guarded(), timeout=timeout, follow_redirects=False, trust_env=False)
