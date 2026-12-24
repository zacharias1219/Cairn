"""Where features register background work, so the worker needs no edits to gain a job."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

Handler = Callable[[uuid.UUID, dict], Awaitable[None]]
Periodic = Callable[[uuid.UUID], Awaitable[None]]

HANDLERS: dict[str, Handler] = {}
PERIODIC: dict[str, tuple[float, Periodic]] = {}


def job(kind: str):
    """Handle queued jobs of this kind. Jobs run at least once, so handlers must be repeatable."""
    def register(fn: Handler) -> Handler:
        HANDLERS[kind] = fn
        return fn
    return register


def every(seconds: float):
    """Run for each tenant, about this often. One tenant's failure never stops another's."""
    def register(fn: Periodic) -> Periodic:
        PERIODIC[f"{fn.__module__}.{fn.__name__}"] = (seconds, fn)
        return fn
    return register
