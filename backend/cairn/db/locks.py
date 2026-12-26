"""Exclusive sections that hold across processes without an open transaction.

Postgres advisory locks belong to a connection. Each process keeps one
connection for them and polls, so a turn that waits on a model or an outside
system for seconds holds neither a transaction nor a pooled connection. If
the process dies its connection closes and Postgres frees every lock.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg
from psycopg import AsyncConnection

from cairn.config import get_settings


class Busy(RuntimeError):
    """Someone else held the lock for the whole time we were willing to wait."""


_conn: AsyncConnection | None = None
_connecting = asyncio.Lock()
_held: set[str] = set()
# Advisory locks are re-entrant within a connection, so tasks of one process take turns here first.
_local: dict[str, tuple[asyncio.Lock, int]] = {}


async def _connection() -> AsyncConnection:
    global _conn
    async with _connecting:
        if _conn is None or _conn.closed:
            _conn = await AsyncConnection.connect(get_settings().app_db_url, autocommit=True)
            for key in _held:  # a dropped connection lost these; take them back before anyone else is served
                await _conn.execute("select pg_try_advisory_lock(hashtextextended(%s, 0))", (key,))
        return _conn


async def _ask(sql: str, key: str) -> bool:
    for attempt in (1, 2):
        try:
            return (await (await (await _connection()).execute(sql, (key,))).fetchone())[0]
        except psycopg.OperationalError:
            if attempt == 2:
                raise
    raise AssertionError("unreachable")


@asynccontextmanager
async def exclusive(key: str, *, wait: float = 120.0) -> AsyncIterator[None]:
    """Hold ``key`` for the duration of the block. ``wait=0`` tries once; raises Busy."""
    deadline = asyncio.get_running_loop().time() + wait
    lock, users = _local.get(key, (asyncio.Lock(), 0))
    _local[key] = (lock, users + 1)
    try:
        if wait <= 0 and lock.locked():
            raise Busy(key)
        try:
            await asyncio.wait_for(lock.acquire(), max(wait, 1.0))
        except TimeoutError:
            raise Busy(key) from None
        try:
            pause = 0.02
            while not await _ask("select pg_try_advisory_lock(hashtextextended(%s, 0))", key):
                if asyncio.get_running_loop().time() + pause > deadline:
                    raise Busy(key)
                await asyncio.sleep(pause)
                pause = min(pause * 1.5, 0.5)
            _held.add(key)
            try:
                yield
            finally:
                _held.discard(key)
                await asyncio.shield(_ask("select pg_advisory_unlock(hashtextextended(%s, 0))", key))
        finally:
            lock.release()
    finally:
        lock, users = _local.pop(key)
        if users > 1:
            _local[key] = (lock, users - 1)


async def close() -> None:
    global _conn
    if _conn is not None:
        await _conn.close()
    _conn = None
