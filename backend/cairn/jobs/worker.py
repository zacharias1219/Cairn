"""The background worker: runs queued jobs and periodic housekeeping.

Features register their work with ``cairn.jobs.registry``; importing them in
``load`` is what puts them on the worker.
"""

from __future__ import annotations

import asyncio
import logging
import time

from cairn.config import get_settings
from cairn.db.core import fetch_all, system_tx
from cairn.jobs import queue
from cairn.jobs.registry import HANDLERS, PERIODIC
from cairn.memory import erasure_log

log = logging.getLogger("cairn.worker")


def load() -> None:
    import cairn.channels.delivery  # noqa: F401
    import cairn.channels.email  # noqa: F401
    import cairn.engine.recovery  # noqa: F401
    import cairn.insights.monitoring  # noqa: F401
    import cairn.insights.reasons  # noqa: F401
    import cairn.jobs.handoff  # noqa: F401
    import cairn.jobs.housekeeping  # noqa: F401
    import cairn.knowledge.drafts  # noqa: F401


async def handle(job: dict) -> None:
    load()
    fn = HANDLERS.get(job["kind"])
    if fn is None:
        raise ValueError(f"unknown job kind {job['kind']}")
    await fn(job["tenant_id"], job["payload"] or {})


async def run_pending(limit: int = 1000) -> int:
    """Run every job that is due now, then return (tests and the CLI)."""
    n = 0
    while n < limit and (job := await queue.claim()) is not None:
        await _run(job)
        n += 1
    return n


async def _run(job: dict) -> None:
    try:
        await handle(job)
        await queue.complete(job["id"])
    except Exception as e:  # noqa: BLE001 - recorded on the job and retried
        log.exception("job %s (%s) failed", job["id"], job["kind"])
        await queue.fail(job, f"{type(e).__name__}: {e}"[:500])


async def periodic(last: dict[str, float], now: float | None = None) -> None:
    load()
    now = time.monotonic() if now is None else now
    due = [(name, fn) for name, (secs, fn) in PERIODIC.items() if now - last.get(name, float("-inf")) >= secs]
    if not due:
        return
    async with system_tx() as conn:
        tenants = [t["id"] for t in await fetch_all(conn, "select id from tenants")]
    for name, fn in due:
        last[name] = now
        for tid in tenants:
            try:
                await fn(tid)
            except Exception:  # noqa: BLE001 - one tenant's failure must not stop the others
                log.exception("periodic %s failed for tenant %s", name, tid)


async def run_forever(stop: asyncio.Event | None = None) -> None:
    s = get_settings()
    last: dict[str, float] = {}
    while not (stop and stop.is_set()):
        try:
            if why := await erasure_log.problem():  # a restored database must not mail people it should have forgotten
                log.error("not working yet: %s", why)
                await asyncio.sleep(5)
                continue
            await queue.reclaim_stale()
            await periodic(last)
            job = await queue.claim()
            if job is None:
                await asyncio.sleep(s.worker_poll_seconds)
            else:
                await _run(job)
        except Exception:  # noqa: BLE001 - keep the worker alive through transient DB errors
            log.exception("worker loop error")
            await asyncio.sleep(2)
