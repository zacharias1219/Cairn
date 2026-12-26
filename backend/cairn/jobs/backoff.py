"""Retry times for deliveries to other people's systems.

The queue's own retries span seconds, which suits our own hiccups. A mail
server or help desk can be down for hours, so those jobs reschedule themselves.
"""

from __future__ import annotations

import datetime as dt

_WAITS = [dt.timedelta(minutes=m) for m in (1, 5, 15, 60, 240, 720)]


def next_try(attempts: int) -> dt.datetime | None:
    """When to try again after this many attempts; None to give up (about 17 hours in)."""
    return dt.datetime.now(dt.UTC) + _WAITS[attempts - 1] if attempts <= len(_WAITS) else None
