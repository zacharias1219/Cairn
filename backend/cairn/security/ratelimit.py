"""Rate limits at the outside edge.

Counters live in this process, like the live chat connections (principle 8:
one API instance). With N instances each limit is up to N times looser; move
``_buckets`` to Postgres or Redis before running a second one.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

from fastapi import HTTPException, Request


@dataclass(frozen=True)
class Limit:
    """Allows ``burst`` at once, refilled evenly over ``per`` seconds."""
    name: str
    burst: int
    per: float


# Sign-in counts failures only: a correct password gives its token back.
LOGIN_ACCOUNT = Limit("login.account", 8, 300)
LOGIN_IP = Limit("login.ip", 40, 300)
CHAT_SESSION_IP = Limit("chat.session.ip", 60, 60)
CHAT_MESSAGE = Limit("chat.message", 20, 60)
CHAT_FEEDBACK = Limit("chat.feedback", 5, 3600)
INBOUND = Limit("inbound", 300, 60)
INBOUND_SENDER = Limit("inbound.sender", 20, 3600)

_MAX_BUCKETS = 50_000
_buckets: dict[tuple[str, str], tuple[float, float]] = {}  # (tokens left, as of)


def take(limit: Limit, key: str, now: float | None = None) -> float:
    """Use one token. Returns 0 when allowed, else the seconds to wait."""
    now = time.monotonic() if now is None else now
    k, rate = (limit.name, key), limit.burst / limit.per
    tokens, at = _buckets.get(k, (float(limit.burst), now))
    tokens = min(limit.burst, tokens + (now - at) * rate)
    if tokens < 1:
        return (1 - tokens) / rate
    if k not in _buckets and len(_buckets) >= _MAX_BUCKETS:
        _forget_oldest()
    _buckets.pop(k, None)  # re-insert at the end, so the dict stays in order of last use
    _buckets[k] = (tokens - 1, now)
    return 0


def give_back(limit: Limit, key: str) -> None:
    k = (limit.name, key)
    if k in _buckets:
        tokens, at = _buckets[k]
        _buckets[k] = (min(limit.burst, tokens + 1), at)


def _forget_oldest() -> None:
    for k in list(_buckets)[:_MAX_BUCKETS // 10]:
        del _buckets[k]


def reset() -> None:
    _buckets.clear()


def client_ip(request: Request) -> str:
    """The peer address. Behind a proxy, set FORWARDED_ALLOW_IPS so uvicorn fills in the real one."""
    return request.client.host if request.client else "unknown"


def enforce(limit: Limit, key: str) -> None:
    wait = take(limit, key)
    if wait:
        raise HTTPException(429, "Too many attempts. Please wait and try again.",
                            headers={"Retry-After": str(math.ceil(wait))})
