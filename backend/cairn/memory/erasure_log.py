"""The erasure log outside the database (section 10).

A restored backup brings erased people back, and it also forgets that they
were erased. So each completed erasure is appended to a file that is not part
of the backup (``CAIRN_ERASURE_LOG_PATH``, on storage of its own), one JSON
object per line. It holds ids, keyed hashes and times, and no personal data.

While that file lists an erasure this database has not carried out, the
service answers nobody: run ``cairn erasures replay``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import time
import uuid
from pathlib import Path

from cairn.config import get_settings
from cairn.db.core import Jsonb, dumps, fetch_all, fetch_one, system_tx, tenant_tx
from cairn.memory.scrub import identifier_hashes

log = logging.getLogger("cairn.erasure")

BACKUP_RETENTION_DAYS = 30
RECHECK_SECONDS = 60


def _path() -> Path | None:
    p = get_settings().erasure_log_path
    return Path(p) if p else None


# ------------------------------------------------------------------ writing

def _append(path: Path, line: str) -> None:
    with open(path, "a+b") as f:
        if f.tell() and (f.seek(-1, os.SEEK_END), f.read(1))[1] != b"\n":
            line = "\n" + line  # a crash cut the last line short
        f.write((line + "\n").encode())
        f.flush()
        os.fsync(f.fileno())


async def record(tenant_id: uuid.UUID) -> int:
    """Append this company's completed erasures that are not in the log yet."""
    path = _path()
    if path is None:
        return 0
    async with tenant_tx(tenant_id) as conn:
        waiting = await fetch_all(conn, "select id, log_entry from erasure_requests where status='completed' and "
                                        "logged_at is null and log_entry is not null order by completed_at for update")
        for r in waiting:
            await asyncio.to_thread(_append, path, dumps(r["log_entry"]))
            await conn.execute("update erasure_requests set logged_at=now() where id=%s", (r["id"],))
    return len(waiting)


# ------------------------------------------------------------------ reading

def _read(path: Path) -> list[dict]:
    out = []
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return out
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            e = json.loads(line)
            uuid.UUID(e["request_id"]), uuid.UUID(e["tenant_id"]), dt.datetime.fromisoformat(e["completed_at"])
            out.append(e)
        except (ValueError, KeyError, TypeError):
            log.error("line %d of the erasure log cannot be read", n)
    return out


async def _unapplied(path: Path) -> tuple[list[dict], int]:
    """Entries this database has not carried out, and how many it logged that the file does not have."""
    entries = await asyncio.to_thread(_read, path)
    async with system_tx() as conn:
        rows = await fetch_all(conn, """
            select id::text, logged_at > now() - make_interval(days => %s) as recent
            from erasure_requests where status='completed'""", (BACKUP_RETENTION_DAYS,))
        tenants = {t["id"] for t in await fetch_all(conn, "select id::text from tenants")}
    done, listed = {r["id"] for r in rows}, {e["request_id"] for e in entries}
    pending = {e["request_id"]: e for e in entries if e["request_id"] not in done and e["tenant_id"] in tenants}
    return list(pending.values()), sum(1 for r in rows if r["recent"] and r["id"] not in listed)


_checked: tuple[object, float] | None = None  # the file as it was when all was well, and when that was


def forget_state() -> None:
    global _checked
    _checked = None


def _signature(path: Path) -> object:
    try:
        s = path.stat()
        return s.st_mtime_ns, s.st_size
    except FileNotFoundError:
        return None


async def problem() -> str | None:
    """Why this service must not serve anyone yet, or None. Cheap enough to ask on every request."""
    global _checked
    path = _path()
    if path is None:
        return None
    now, seen = time.monotonic(), _signature(path)
    if _checked and _checked[0] == seen and now - _checked[1] < RECHECK_SECONDS:
        return None
    pending, missing = await _unapplied(path)
    if pending:
        return f"{len(pending)} erasures must be replayed first: run `cairn erasures replay`"
    if missing:
        return f"the erasure log is missing {missing} erasures this database recorded; check CAIRN_ERASURE_LOG_PATH"
    _checked = (seen, now)
    return None


# ------------------------------------------------------------------- replay

async def replay() -> int:
    """After a restore: carry out every logged erasure this database does not know about."""
    from cairn.memory.store import erase_in_tx

    path = _path()
    if path is None:
        return 0
    pending, _ = await _unapplied(path)
    for e in pending:
        tid, done_at = uuid.UUID(e["tenant_id"]), dt.datetime.fromisoformat(e["completed_at"])
        async with tenant_tx(tid) as conn:
            # Someone who signed up again after the erasure is a new customer and stays.
            people = await fetch_all(conn, "select id, email, phone, crm_id from customers where created_at <= %s", (done_at,))
            known = set(e.get("identifiers") or [])
            counts: dict[str, int] = {}
            for p in people:
                if str(p["id"]) == e["customer_id"] or known & set(identifier_hashes(tid, p)):
                    for k, n in (await erase_in_tx(conn, tid, p["id"])).items():
                        counts[k] = counts.get(k, 0) + n
            receipt = {"request_id": e["request_id"], "completed_at": e["completed_at"], "counts": counts,
                       "note": "Replayed from the erasure log after a restore."}
            await fetch_one(conn, """
                insert into erasure_requests (id, tenant_id, customer_id, requested_by, requested_at, completed_at,
                  status, receipt, log_entry, logged_at)
                values (%s,%s,%s,'erasure log',%s,%s,'completed',%s,%s,now())
                on conflict (id) do update set status='completed', completed_at=excluded.completed_at, error=null,
                  receipt=excluded.receipt, log_entry=excluded.log_entry, logged_at=now() returning id""",
                (e["request_id"], tid, e["customer_id"], done_at, done_at, Jsonb(receipt), Jsonb(e)))
    forget_state()
    return len(pending)
