"""Erasure removes one person completely, and nobody else (F7, section 10).

Harmful results: a trace of the person left anywhere, another person's data deleted, an erasure that fails
without anyone noticing, and a restored backup that brings an erased person back."""

from __future__ import annotations

import datetime as dt
import json
import uuid

import psycopg
import pytest

from cairn.channels.message import CustomerRef
from cairn.channels.service import start_conversation
from cairn.config import get_settings
from cairn.db.core import Jsonb, fetch_all, fetch_one, system_tx, tenant_tx
from cairn.jobs import worker
from cairn.memory import erasure_log
from cairn.memory.scrub import STAFF_COLUMNS, STAFF_TABLES
from cairn.memory.store import erase_customer, remember
from cairn.outcomes.engine import close_conversation, finalize_due

from .helpers import new_conversation, one, rows, say
from .test_access import http


@pytest.fixture
async def shop(database):
    from cairn.tenancy import provision_demo

    return await provision_demo(f"era-{uuid.uuid4().hex[:8]}")


def person() -> dict:
    n = uuid.uuid4().hex[:8]
    return {"email": f"p{n}@corp.example", "phone": f"+1415{int(n, 16) % 10**7:07d}", "crm_id": f"CRM-{n}"}


async def customer(tid, p: dict) -> tuple[uuid.UUID, uuid.UUID]:
    return await start_conversation(tid, "web", CustomerRef(**p, verified=True))


def is_uuid(v: str) -> bool:
    return len(v) == 36 and v.count("-") == 4


async def everywhere(needles: list[str]) -> list[str]:
    """Every column of every table, found in the catalog, that still holds one of these values."""
    found = []
    async with system_tx() as conn:
        cols = await fetch_all(conn, """
            select c.table_name as t, c.column_name as c from information_schema.columns c
            join information_schema.tables b using (table_schema, table_name)
            where table_schema='public' and b.table_type='BASE TABLE' and c.data_type <> 'USER-DEFINED'""")
        assert len({c["t"] for c in cols}) > 25
        for c in cols:
            if c["t"] in {"users", "tenants"} or c["c"] in {"actor_label", "approver_label", "requested_by"}:
                continue
            # The record of the erasure itself names the customer by id, and by nothing else.
            wanted = [n.lower() for n in needles if c["t"] != "erasure_requests" or not is_uuid(n)]
            hit = await fetch_one(conn, f'''select 1 from "{c['t']}" where strpos(lower("{c['c']}"::text), any_of.v) > 0
                                            '''.replace("where strpos", "cross join unnest(%s::text[]) any_of(v) where strpos") + " limit 1",
                                  (wanted,))
            if hit:
                found.append(f"{c['t']}.{c['c']}")
    return found


def test_only_staff_records_are_left_out_of_the_sweep():
    assert set(STAFF_TABLES) == {"users", "tenants"}
    assert set(STAFF_COLUMNS) == {"actor_label", "approver_label", "requested_by"}


async def test_nothing_is_left_in_any_column_of_any_table(client, acme, sandbox):
    p = person()
    sandbox.orders["A1002"]["customer_email"] = p["email"]
    cid, cust = await customer(acme, p)
    await say(acme, cid, f"Where is order A1002? Call me on {p['phone'][:5]} {p['phone'][5:8]}-{p['phone'][8:]}", p["email"])
    await close_conversation(acme, cid)
    await remember(acme, cid)
    # They signed an outside agent in on the consent page, before anyone knew who they were.
    r = await client.get("/pap/v1/acme/authorize", params={
        "agent": "agent://meta.ai/personal", "redirect_uri": "https://a.example/cb", "code_challenge": "c" * 43})
    sid = r.text.split("/authorize/")[1].split('"')[0]
    for order in ("A9999", "A1002"):
        await client.post(f"/pap/v1/acme/authorize/{sid}", data={"email": p["email"].upper(), "order_id": order})
    # Someone saved their case as a test, exported their data, and another customer mentioned them.
    assert (await client.post("/api/evals/cases", json={
        "key": "custom.from.real", "name": f"As reported by {p['email']}", "turns": [{"say": f"hi\n{p['email']}"}]})).is_success
    assert (await client.get(f"/api/customers/{cust}/export")).is_success
    friend = person()
    other, _ = await customer(acme, friend)
    await say(acme, other, f"My partner is {p['email'].title()}. Do gift cards expire?", friend["email"])

    receipt = await erase_customer(acme, cust, "test")

    digits = p["phone"][-7:]
    assert await everywhere([p["email"], p["phone"], p["crm_id"], str(cust), digits, f"{digits[:3]}-{digits[3:]}"]) == []
    assert receipt["counts"]["eval_cases_redacted"] and receipt["counts"]["admin_audit_redacted"]
    assert (await one(acme, "select count(*) as n from messages where conversation_id=%s", (other,)))["n"] == 2, \
        "the friend keeps their conversation, without the erased person's address"
    trail = await rows(acme, "select target from admin_audit where action in ('privacy.export','privacy.erase') "
                             "order by id desc limit 2")
    assert len({t["target"] for t in trail}) == 1 and trail[0]["target"].startswith("customer:erased-"), \
        "the audit log still shows that both actions concerned one person"


@pytest.mark.parametrize("mine, theirs", [
    ("am@corp.example", "sam@corp.example"), ("lee@corp.example", "ashlee@corp.example"),
    ("kim@corp.example", "kim@corp.example.org"), ("jo@corp.example", "x.jo@corp.example"),
])
async def test_people_with_similar_addresses_are_left_alone(shop, sandbox, mine, theirs):
    _, cust = await customer(shop, {"email": mine})
    kept = await new_conversation(shop)
    await say(shop, kept, f"Do gift cards expire? I am {theirs}")
    gone = await new_conversation(shop)
    await say(shop, gone, f"Do gift cards expire? I am ({mine.upper()}).")
    await erase_customer(shop, cust, "test")
    left = await rows(shop, "select content from messages where role='customer'")
    assert [m["content"] for m in left] == [f"Do gift cards expire? I am {theirs}"]


async def test_built_in_test_cases_survive_the_erasure_of_a_demo_customer(shop, sandbox):
    _, cust = await customer(shop, {"email": "maya.chen@example.com"})
    before = await one(shop, "select count(*) as n from eval_cases where spec::text like '%maya.chen@example.com%'")
    await erase_customer(shop, cust, "test")
    after = await one(shop, "select count(*) as n from eval_cases where spec::text like '%maya.chen@example.com%'")
    assert before["n"] == after["n"] > 0


# ----------------------------------------------------------------- billing

async def test_a_pending_resolution_is_never_charged_after_erasure(shop, sandbox):
    p = person()
    cid, cust = await customer(shop, p)
    await say(shop, cid, "Do gift cards expire?", p["email"])
    assert (await close_conversation(shop, cid))["type"] == "resolved"
    async with tenant_tx(shop) as conn:
        await conn.execute("insert into customer_signals (tenant_id, conversation_id, customer_id, kind, value) "
                           "values (%s,%s,%s,'csat',1)", (shop, cid, cust))
    await erase_customer(shop, cust, "test")
    await finalize_due(shop, now=dt.datetime.now(dt.UTC) + dt.timedelta(days=9))
    o = await one(shop, "select * from outcomes where conversation_id=%s", (cid,))
    assert o["status"] == "final" and not o["billable"] and not o["amount_usd"] and "erased" in o["nonbillable_reason"]


# ------------------------------------------------------- requests, jobs, SLA

async def test_the_console_queues_an_erasure_and_can_follow_it(client, acme, sandbox):
    _, cust = await customer(acme, person())
    r = await client.post(f"/api/customers/{cust}/erase")
    assert r.status_code == 202 and r.json()["status"] == "queued"
    rid = r.json()["id"]
    assert dt.datetime.fromisoformat(r.json()["due_at"]) - dt.datetime.fromisoformat(r.json()["requested_at"]) \
        == dt.timedelta(hours=72)
    assert (await client.post(f"/api/customers/{cust}/erase")).json()["id"] == rid, "asking twice is one request"
    await worker.run_pending()
    done = (await client.get(f"/api/erasures/{rid}")).json()
    assert done["status"] == "completed" and done["receipt"]["counts"]["customers"] == 1 and not done["overdue"]
    assert (await client.get(f"/api/customers/{cust}")).status_code == 404


async def test_an_erasure_can_be_waited_for(client, acme):
    _, cust = await customer(acme, person())
    r = await client.post(f"/api/customers/{cust}/erase?wait=true")
    assert r.status_code == 200 and r.json()["receipt"]["counts"]["customers"] == 1


async def test_a_failed_erasure_is_kept_on_record_and_can_be_repeated(client, acme, monkeypatch):
    from cairn.memory import store

    p = person()
    cid, cust = await customer(acme, p)

    def broken(*_):
        raise RuntimeError("cache is down")
    monkeypatch.setattr(store, "CACHE_HOOKS", [broken])
    with pytest.raises(RuntimeError):
        await erase_customer(acme, cust, "test")
    listed = (await client.get("/api/erasures")).json()
    req = next(e for e in listed["items"] if e["customer_id"] == str(cust))
    assert req["status"] == "failed" and "RuntimeError" in req["error"] and p["email"] not in json.dumps(req)
    assert listed["sla"]["hours"] == 72 and listed["sla"]["failed"] >= 1
    assert await one(acme, "select 1 from conversations where id=%s", (cid,)), "all or nothing"
    async with tenant_tx(acme) as conn:
        await conn.execute("update erasure_requests set requested_at = now() - interval '73 hours' where id=%s", (req["id"],))
    listed = (await client.get("/api/erasures")).json()
    assert next(e for e in listed["items"] if e["id"] == req["id"])["overdue"] and listed["sla"]["overdue"] >= 1
    monkeypatch.undo()
    again = (await client.post(f"/api/customers/{cust}/erase?wait=true")).json()
    assert again["id"] == req["id"] and again["status"] == "completed" and again["error"] is None
    assert again["overdue"], "it was late, and the record says so"


# ----------------------------------------------------- surviving a restore

@pytest.fixture
def log_file(tmp_path, monkeypatch):
    path = tmp_path / "erasures.jsonl"
    monkeypatch.setattr(get_settings(), "erasure_log_path", str(path))
    erasure_log.forget_state()
    yield path
    erasure_log.forget_state()
    with psycopg.connect(get_settings().admin_db_url) as conn:  # the file is gone, so the database must not expect it
        conn.execute("update erasure_requests set logged_at=null")


async def dump(tid, cust) -> dict[str, list[dict]]:
    """The rows a backup would hold for this customer."""
    async with system_tx() as conn:
        out = {"customers": await fetch_all(conn, "select * from customers where id=%s", (cust,)),
               "conversations": await fetch_all(conn, "select * from conversations where customer_id=%s", (cust,)),
               "messages": await fetch_all(conn, "select * from messages where customer_id=%s", (cust,))}
    assert out["messages"]
    return out


async def restore(tid, backup: dict[str, list[dict]]) -> None:
    async with system_tx() as conn:
        await conn.execute("delete from erasure_requests where tenant_id=%s", (tid,))  # the backup is older than these
        for table, found in backup.items():
            for r in found:
                cols = list(r)
                await conn.execute(f"insert into {table} ({','.join(cols)}) values ({','.join(['%s'] * len(cols))})",
                                   [Jsonb(v) if isinstance(v, (dict, list)) and c != "issues" else v for c, v in r.items()])
    erasure_log.forget_state()  # a restore comes with a restart


async def test_a_restored_backup_serves_nobody_until_erasures_are_replayed(shop, sandbox, log_file):
    p = person()
    cid, cust = await customer(shop, p)
    await say(shop, cid, "Do gift cards expire?", p["email"])
    backup = await dump(shop, cust)
    receipt = await erase_customer(shop, cust, "test")
    text = log_file.read_text()
    assert len(text.splitlines()) == 1
    assert not [v for v in p.values() if v.lower() in text.lower()], "the log holds no personal data"
    entry = json.loads(text)
    assert entry["request_id"] == receipt["request_id"] and entry["customer_id"] == str(cust) and entry["identifiers"]
    async with http() as c:
        assert (await c.get("/readyz")).status_code == 200

        await restore(shop, backup)
        r = await c.get("/readyz")
        assert r.status_code == 503 and "erasure" in r.json()["problem"]
        assert (await c.get("/v1/widget/config", params={"key": "x"})).status_code == 503, "no traffic at all"
        assert (await c.get("/healthz")).status_code == 200

        assert await erasure_log.replay() == 1
        assert (await c.get("/readyz")).status_code == 200
    assert await everywhere([p["email"], str(cust)]) == []
    assert await erasure_log.replay() == 0
    assert (await one(shop, "select status from erasure_requests where id=%s", (receipt["request_id"],)))["status"] == "completed"


async def test_a_replay_leaves_someone_who_came_back_later(shop, sandbox, log_file):
    p = person()
    _, cust = await customer(shop, p)
    await erase_customer(shop, cust, "test")
    _, again = await customer(shop, p)
    async with system_tx() as conn:
        await conn.execute("delete from erasure_requests where tenant_id=%s", (shop,))
    erasure_log.forget_state()
    await erasure_log.replay()
    assert await one(shop, "select 1 from customers where id=%s", (again,)), "a new customer since the erasure"


async def test_a_replay_finds_the_person_under_another_id(shop, sandbox, log_file):
    """The record in the backup can be one that was merged away before the erasure."""
    p = person()
    _, cust = await customer(shop, p)
    await erase_customer(shop, cust, "test")
    async with system_tx() as conn:
        await conn.execute("delete from erasure_requests where tenant_id=%s", (shop,))
        await conn.execute("insert into customers (tenant_id, email, created_at) values (%s,%s, now() - interval '1 year')",
                           (shop, p["email"]))
    erasure_log.forget_state()
    assert await erasure_log.replay() == 1
    assert await one(shop, "select 1 from customers where email=%s", (p["email"],)) is None


async def test_a_missing_log_is_not_taken_for_an_empty_one(shop, log_file):
    _, cust = await customer(shop, person())
    await erase_customer(shop, cust, "test")
    log_file.unlink()
    erasure_log.forget_state()
    async with http() as c:
        r = await c.get("/readyz")
    assert r.status_code == 503 and "missing" in r.json()["problem"]
    async with system_tx() as conn:
        await conn.execute("delete from erasure_requests where tenant_id=%s", (shop,))


async def test_an_erasure_that_could_not_be_logged_is_logged_later(shop, log_file, monkeypatch):
    _, cust = await customer(shop, person())
    monkeypatch.setattr(get_settings(), "erasure_log_path", str(log_file.parent / "not-mounted" / "e.jsonl"))
    receipt = await erase_customer(shop, cust, "test")
    monkeypatch.setattr(get_settings(), "erasure_log_path", str(log_file))
    from cairn.jobs.housekeeping import log_erasures

    await log_erasures(shop)
    await log_erasures(shop)
    assert [json.loads(line)["request_id"] for line in log_file.read_text().splitlines()] == [receipt["request_id"]]


# ----------------------------------------------------------------- recall

async def test_memory_is_recalled_only_for_someone_who_proved_who_they_are(shop, sandbox):
    p = person()
    cid, cust = await customer(shop, p)
    await say(shop, cid, "Do gift cards expire?", p["email"])
    await close_conversation(shop, cid)
    assert await remember(shop, cid)

    async def recalled(conversation, email=None, verified=False) -> bool:
        res = await say(shop, conversation, "Do gift cards expire?", email, verified)
        t = await one(shop, "select output from turn_traces where turn_id=%s and step='retrieve'", (res.turn_id,))
        return bool(t["output"]["memory"])

    proven, _ = await customer(shop, {"email": p["email"]})
    assert await recalled(proven, p["email"], True)
    spoofed, linked = await start_conversation(shop, "email", CustomerRef(email=p["email"]), verified=False)
    assert linked == cust and not await recalled(spoofed)
    # Proving to be someone else does not open this customer's memory either.
    async with tenant_tx(shop) as conn:
        await conn.execute("update conversations set state=%s where id=%s",
                           (Jsonb({"facts": {"verified": True, "email": "sam.patel@example.com"}}), spoofed))
    assert not await recalled(spoofed)


async def test_remembering_twice_keeps_one_copy(shop, sandbox):
    p = person()
    cid, cust = await customer(shop, p)
    await say(shop, cid, "Do gift cards expire?", p["email"])
    await close_conversation(shop, cid)
    n = await remember(shop, cid)
    await remember(shop, cid)
    assert (await one(shop, "select count(*) as n from memory_items where customer_id=%s", (cust,)))["n"] == n


async def test_replaying_from_the_command_line(shop, log_file, monkeypatch):
    from .test_cli import cairn

    assert "CAIRN_ERASURE_LOG_PATH" in cairn("erasures", "replay").stderr
    monkeypatch.setenv("CAIRN_ERASURE_LOG_PATH", str(log_file))
    r = cairn("erasures", "replay")
    assert r.returncode == 0 and "replayed: 0" in r.stdout, r.stderr
