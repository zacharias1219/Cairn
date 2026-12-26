"""Migrations on databases that are already in use."""

import re
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from cairn.db import migrate as m

from .conftest import BASE, DB

SAMPLES = {"text": "'x'", "uuid": "gen_random_uuid()", "jsonb": "'{}'", "timestamptz": "now()", "bool": "false",
           "int4": "1", "int8": "1", "numeric": "1", "float8": "1", "bytea": "'x'", "_text": "'{}'",
           "vector": "array_fill(0, array[384])::vector"}


def test_concurrent_migrations_take_turns():
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: m.migrate(verbose=False), range(8)))
    assert results == [[]] * 8


@pytest.fixture
def original_url():
    """A database at the first release's schema."""
    name = f"{DB}_upgrade"
    with psycopg.connect(f"{BASE}/postgres", autocommit=True) as conn:
        conn.execute(f'drop database if exists "{name}" with (force)')
        conn.execute(f'create database "{name}"')
        yield f"{BASE}/{name}"
        conn.execute(f'drop database "{name}" with (force)')


def _bare_row_everywhere(conn: psycopg.Connection) -> int:
    """One row per table holding only what the schema insists on. Returns the number of tables."""
    tables = [r[0] for r in conn.execute("select relname from pg_class where relnamespace='public'::regnamespace "
                                         "and relkind='r' and relname <> 'schema_migrations'")]
    waiting = list(tables)
    while waiting:
        t = waiting.pop(0)
        parents = {c: (pt, pc) for c, pt, pc in conn.execute("""
            select a.attname, k.confrelid::regclass::text, b.attname from pg_constraint k
            join pg_attribute a on a.attrelid=k.conrelid and a.attnum=k.conkey[1]
            join pg_attribute b on b.attrelid=k.confrelid and b.attnum=k.confkey[1]
            where k.contype='f' and k.conrelid=%s::regclass""", (t,))}
        allowed = dict(re.findall(r"\((\w+) = ANY \(ARRAY\['([^']+)'", " ".join(r[0] for r in conn.execute(
            "select pg_get_constraintdef(oid) from pg_constraint where contype='c' and conrelid=%s::regclass", (t,)))))
        needed = conn.execute("select column_name, udt_name from information_schema.columns where table_schema='public' "
                              "and table_name=%s and is_nullable='NO' and column_default is null", (t,)).fetchall()
        if any(parents[c][0] in waiting for c, _ in needed if c in parents):
            waiting.append(t)
            continue
        values = [f"(select {parents[c][1]} from {parents[c][0]} limit 1)" if c in parents
                  else f"'{allowed[c]}'" if c in allowed else SAMPLES[udt] for c, udt in needed]
        conn.execute(f"insert into {t} ({', '.join(c for c, _ in needed)}) values ({', '.join(values)})")
    return len(tables)


def test_a_database_in_use_upgrades_from_the_first_release(original_url, monkeypatch):
    every = m._migration_files()
    with monkeypatch.context() as at_first_release:
        at_first_release.setattr(m, "_migration_files", lambda: every[:1])
        m.migrate(original_url, verbose=False)
    with psycopg.connect(original_url, autocommit=True) as conn:
        assert _bare_row_everywhere(conn) > 20
    assert m.migrate(original_url, verbose=False) == [name for name, _ in every[1:]]
