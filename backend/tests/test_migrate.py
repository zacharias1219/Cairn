"""Several API replicas may start, and migrate, at the same moment."""

from concurrent.futures import ThreadPoolExecutor

from cairn.db.migrate import migrate


def test_concurrent_migrations_take_turns():
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: migrate(verbose=False), range(8)))
    assert results == [[]] * 8
