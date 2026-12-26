"""One conversation, one worker at a time, in every process."""

import asyncio

import psycopg
import pytest

from cairn.config import get_settings
from cairn.db.locks import Busy, exclusive


async def test_tasks_in_one_process_take_turns(database):
    order = []

    async def job(n):
        async with exclusive("k1"):
            order.append(f"in{n}")
            await asyncio.sleep(0.01)
            order.append(f"out{n}")
    await asyncio.gather(job(1), job(2))
    assert order in (["in1", "out1", "in2", "out2"], ["in2", "out2", "in1", "out1"])


async def test_another_process_keeps_us_out_until_it_dies(database):
    other = await psycopg.AsyncConnection.connect(get_settings().app_db_url, autocommit=True)
    await other.execute("select pg_advisory_lock(hashtextextended('k2', 0))")
    with pytest.raises(Busy):
        async with exclusive("k2", wait=0):
            pass
    with pytest.raises(Busy):
        async with exclusive("k2", wait=0.1):
            pass
    waiting = asyncio.create_task(_take("k2"))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    await other.close()  # a crashed process
    assert await asyncio.wait_for(waiting, 3)


async def test_the_lock_is_free_again_after_an_error(database):
    with pytest.raises(ValueError):
        async with exclusive("k3"):
            raise ValueError
    assert await _take("k3")


async def _take(key):
    async with exclusive(key, wait=3):
        return True
