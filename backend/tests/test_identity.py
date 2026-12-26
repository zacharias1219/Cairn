"""One person, one record: matching, filling in and merging customers across channels."""

import secrets
import time

import psycopg
import pytest

from cairn.channels.message import CustomerRef
from cairn.channels.service import start_conversation
from cairn.db.core import tenant_tx
from cairn.memory.store import ERASURE_REGISTRY, erase_customer
from cairn.security.crypto import identity_signature

from .helpers import one, rows, say
from .test_access import http
from .test_chat_session import open_session


def person(**keys) -> dict:
    n = secrets.token_hex(4)
    everything = {"email": f"{n}@example.com", "phone": f"+1555{int(n, 16)}", "crm_id": f"C-{n}"}
    return {k: everything[k] for k in everything if keys.get(k, True)}


async def contact(tid, *, verified: bool, **keys):
    _, customer = await start_conversation(tid, "web", CustomerRef(**keys, verified=verified))
    return customer


async def record(tid, customer) -> dict | None:
    return await one(tid, "select email, phone, crm_id, memory_consent from customers where id=%s", (customer,))


async def test_details_learned_later_complete_the_same_record(acme):
    p = person()
    a = await contact(acme, verified=True, phone=p["phone"])
    b = await contact(acme, verified=True, phone=p["phone"], email=p["email"].upper())
    c = await contact(acme, verified=True, email=p["email"], crm_id=p["crm_id"])
    assert a == b == c
    r = await record(acme, a)
    assert (r["email"], r["phone"], r["crm_id"]) == (p["email"], p["phone"], p["crm_id"])


async def test_two_records_become_one_when_a_verified_message_links_them(acme, sandbox):
    p = person()
    conv_a, a = await start_conversation(acme, "web", CustomerRef(email=p["email"], verified=True))
    conv_b, b = await start_conversation(acme, "web", CustomerRef(crm_id=p["crm_id"]))
    assert a != b
    await say(acme, conv_b, "I want to talk to a human please")  # leaves rows in most customer tables
    before = await counts(acme, b)
    assert before["messages"] and before["turn_traces"] and before["handoffs"] and before["checkpoints"]
    kept = await contact(acme, verified=True, email=p["email"], crm_id=p["crm_id"])
    assert kept in (a, b)
    gone = b if kept == a else a
    assert await record(acme, gone) is None and not any((await counts(acme, gone)).values())
    after = await counts(acme, kept)
    assert after["turn_traces"] == before["turn_traces"] and after["conversations"] == 3
    states = await rows(acme, "select distinct state->>'customer_id' as c from checkpoints where conversation_id=%s", (conv_b,))
    assert [s["c"] for s in states] == [str(kept)], "a turn resumed later finds the kept record"
    await erase_customer(acme, kept, "test")
    assert not await rows(acme, "select id from conversations where id = any(%s)", ([conv_a, conv_b],))


async def counts(tid, customer) -> dict:
    out = {}
    for t in ERASURE_REGISTRY:
        if t != "customers":
            out[t] = (await one(tid, f"select count(*) as n from {t} where customer_id=%s", (customer,)))["n"]
    return out


async def test_an_unverified_message_changes_nobodys_record(acme):
    p, victim = person(), person()
    v = await contact(acme, verified=True, email=victim["email"])
    c = await contact(acme, verified=True, crm_id=p["crm_id"])
    await contact(acme, verified=False, email=victim["email"], crm_id=p["crm_id"], phone=p["phone"])
    assert (await record(acme, v))["crm_id"] is None and (await record(acme, v))["phone"] is None
    assert (await record(acme, c))["email"] is None


async def test_people_who_share_a_phone_stay_two_people(acme):
    a, b = person(), person()
    first = await contact(acme, verified=True, email=a["email"], phone=a["phone"])
    second = await contact(acme, verified=True, email=b["email"], phone=a["phone"])
    assert first != second
    assert (await record(acme, first))["email"] == a["email"]
    assert (await contact(acme, verified=True, email=a["email"])) == first


async def test_a_new_email_for_a_known_customer_number_updates_the_record(acme):
    p = person()
    a = await contact(acme, verified=True, crm_id=p["crm_id"], email="old-" + p["email"])
    assert await contact(acme, verified=True, crm_id=p["crm_id"], email=p["email"]) == a
    assert (await record(acme, a))["email"] == p["email"]


async def test_merging_keeps_a_no_to_memory(acme):
    p = person()
    a = await contact(acme, verified=True, email=p["email"])
    b = await contact(acme, verified=True, crm_id=p["crm_id"])
    await rows(acme, "update customers set memory_consent=false where id=%s returning id", (b,))
    assert not (await record(acme, await contact(acme, verified=True, **person(phone=False) | {
        "email": p["email"], "crm_id": p["crm_id"]})))["memory_consent"]
    assert a


async def test_the_company_chooses_which_details_identify_people(client, acme):
    p = person()
    try:
        r = await client.patch("/api/settings", json={"identity_keys": ["email"]})
        assert r.status_code == 200, r.text
        a = await contact(acme, verified=True, email=p["email"], phone=p["phone"])
        b = await contact(acme, verified=True, email="other-" + p["email"], phone=p["phone"])
        assert a != b and (await record(acme, a))["phone"] is None
        for bad in ([], ["phone"], ["email", "shoe size"], ["email", "email"]):
            assert (await client.patch("/api/settings", json={"identity_keys": bad})).status_code == 422, bad
    finally:
        await client.patch("/api/settings", json={"identity_keys": ["crm_id", "email", "phone"]})


async def test_the_trail_stays_append_only_during_a_merge(acme, sandbox):
    conv, _ = await start_conversation(acme, "web", CustomerRef(**person()))
    await say(acme, conv, "Is shipping free?")
    with pytest.raises(psycopg.errors.RaiseException):
        async with tenant_tx(acme) as conn:
            await conn.execute("select set_config('cairn.merge', 'on', true)")
            await conn.execute("update turn_traces set summary='rewritten' where conversation_id=%s", (conv,))


async def test_a_store_can_vouch_for_its_own_customer_number(acme):
    shop = await one(acme, "select widget_key as key, identity_secret as secret from tenants where id=%s", (acme,))
    p, now = person(), int(time.time())
    crm = await contact(acme, verified=True, crm_id=p["crm_id"])
    good = {"email": p["email"], "customer_id": p["crm_id"], "issued_at": now,
            "signature": identity_signature(shop["secret"], p["email"], now, customer_id=p["crm_id"])}
    assert (await open_session(shop, customer={**good, "customer_id": "C-someone-else"}))["identity"] == "invalid"
    assert (await open_session(shop, customer={**good, "customer_id": None}))["identity"] == "invalid"
    s = await open_session(shop, customer=good)
    assert s["verified"]
    assert (await record(acme, crm))["email"] == p["email"]
    again = await open_session(shop, s["session_token"], good)
    assert again["resumed"]


async def test_extra_details_cannot_be_shifted_between_fields(acme):
    shop = await one(acme, "select widget_key as key, identity_secret as secret from tenants where id=%s", (acme,))
    now = int(time.time())
    sig = identity_signature(shop["secret"], "a@example.com", now, customer_id="C1", phone="+1")
    for claim in ({"email": "a@example.com:C1", "phone": "+1"}, {"email": "a@example.com", "customer_id": "C1:+1"},
                  {"email": "a@example.com", "phone": "C1:+1"}, {"email": "a@example.com:C1:+1"}):
        async with http() as c:
            r = await c.post("/v1/chat/sessions", json={"key": shop["key"], "customer": {**claim, "issued_at": now, "signature": sig}})
        assert r.status_code == 422 or r.json()["identity"] == "invalid", claim
