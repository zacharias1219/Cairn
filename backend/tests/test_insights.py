"""Why people write in, and numbers anyone can check (F13).

Harmful results: a dashboard number nobody can reproduce, a resolution rate that looks better because hard
conversations dropped out of it, and a customer's details showing up in a label."""

from __future__ import annotations

import datetime as dt
import uuid

import psycopg
import pytest
from psycopg.rows import dict_row

from cairn.config import get_settings
from cairn.db.core import tenant_tx
from cairn.insights import reasons
from cairn.insights.queries import run
from cairn.outcomes.engine import close_conversation, finalize_due

from .helpers import new_conversation, one, rows, say


@pytest.fixture
async def shop(database):
    from cairn.tenancy import provision_demo

    return await provision_demo(f"ins-{uuid.uuid4().hex[:8]}")


async def chat(tid, *texts: str, email: str | None = None) -> uuid.UUID:
    cid = await new_conversation(tid, email)
    for t in texts:
        await say(tid, cid, t, email)
    await close_conversation(tid, cid)
    return cid


GIFT = ["Do gift cards expire?", "When does a gift card expire?", "Can gift cards expire after a year?",
        "I have a gift card, does it expire?"]
ORDERS = ["Where is my order A1002?", "Where is order A1005?", "Has order A1007 shipped, where is it?"]


async def test_conversations_about_one_thing_share_a_reason(shop, sandbox):
    gift = [await chat(shop, t) for t in GIFT]
    order = [await chat(shop, t) for t in ORDERS]
    human = [await chat(shop, "Let me talk to a human please") for _ in range(3)]
    await reasons.update(shop)
    of = {r["conversation_id"]: r["reason_id"] for r in await rows(shop, "select * from conversation_topics")}
    groups = [{of[c] for c in cs} for cs in (gift, order, human)]
    assert all(len(g) == 1 and None not in g for g in groups) and len(set.union(*groups)) == 3
    m = (await run(shop, 30))["metrics"]
    by = {r["reason"]: r for r in m["contact_reasons"]["rows"]}
    assert "Gift cards" in " ".join(by) and list(by.values())[0]["conversations"] == 4, "largest first"
    worst = m["contact_reasons_by_poor_outcome"]["rows"][0]
    assert worst["conversations"] == 3 and worst["poor_outcome_pct"] == 100, "everyone who asked for a person"


async def test_reasons_keep_their_name_and_id_as_conversations_come_in(shop, sandbox):
    for t in GIFT:
        await chat(shop, t)
    await reasons.update(shop)
    before = await rows(shop, "select id, label from contact_reasons")
    for t in ORDERS:
        await chat(shop, t)
    await chat(shop, "Do my gift cards expire?")
    await reasons.update(shop)
    after = await rows(shop, "select id, label from contact_reasons")
    assert before[0] in after and len(after) == 2
    n = await one(shop, "select count(*) as n from conversation_topics where reason_id=%s", (before[0]["id"],))
    assert n["n"] == 5


async def test_the_same_conversations_always_give_the_same_groups():
    from cairn.knowledge.embed import embed

    vectors = [await embed(t) for t in GIFT + ORDERS]
    first = reasons.cluster(vectors)
    assert first == reasons.cluster(vectors)
    shuffled = [vectors[i] for i in (6, 2, 4, 0, 5, 1, 3)]
    again = reasons.cluster(shuffled)

    def groups(labels, order):
        out: dict = {}
        for i, g in zip(order, labels, strict=True):
            out.setdefault(g, set()).add(i)
        return sorted(map(sorted, out.values()))
    assert groups(first, range(7)) == groups(again, (6, 2, 4, 0, 5, 1, 3)), "whatever order they came in"


async def test_one_person_never_makes_a_reason_and_no_details_are_kept(shop, sandbox):
    email = f"z{uuid.uuid4().hex[:8]}@example.com"
    await chat(shop, f"Where is order A1002? I am Zebulon at {email}, 22 Pine St, Denver, CO 80203", email=email)
    await reasons.update(shop)
    t = await one(shop, "select * from conversation_topics")
    assert t["reason_id"] is None and not await rows(shop, "select 1 from contact_reasons")
    assert not [x for x in (email, "A1002", "Pine St") if x in t["summary"]] and "order status" in t["summary"]
    m = (await run(shop, 30))["metrics"]["contact_reasons"]["rows"]
    assert m == [{"reason": "Other", "conversations": 1, "poor_outcomes": 0, "poor_outcome_pct": 0}]


# ------------------------------------------------------------------ numbers

async def test_every_number_can_be_reproduced_from_the_text_shown_next_to_it(client, acme, sandbox):
    await chat(acme, "Do gift cards expire?")
    await chat(acme, "Let me talk to a human please")
    await finalize_due(acme, now=dt.datetime.now(dt.UTC) + dt.timedelta(hours=80))
    await reasons.update(acme)
    page = (await client.get("/api/overview")).json()
    metrics = {**page["metrics"], **page["live_metrics"]}
    assert {"verified_resolution_rate", "contact_reasons", "supervisor_interventions", "active_conversations"} <= set(metrics)
    with psycopg.connect(get_settings().app_db_url, row_factory=dict_row) as conn:
        for key, m in metrics.items():
            for statement in m["reproduce"].split(";\n"):
                cur = conn.execute(statement)
            again = [{k: _plain(v) for k, v in r.items()} for r in cur.fetchall()]
            conn.rollback()
            assert again == m["rows"], key
    assert page["live"]["active"] == metrics["active_conversations"]["rows"][0]["n"]


def _plain(v):
    if isinstance(v, uuid.UUID | dt.date):
        return v.isoformat() if isinstance(v, dt.date) else str(v)
    return float(v) if type(v).__name__ == "Decimal" else v


async def test_the_resolution_rate_covers_what_the_agent_is_meant_to_solve(shop, sandbox):
    solved = await chat(shop, "Do gift cards expire?")
    await chat(shop, "Write me a poem about the ocean")          # not something it is meant to solve
    gave_up = await chat(shop, "Where is my package?", "Let me talk to a human")  # but this is, though a person took over
    await finalize_due(shop, now=dt.datetime.now(dt.UTC) + dt.timedelta(hours=80))
    [r] = (await run(shop, 30, ["verified_resolution_rate"]))["metrics"]["verified_resolution_rate"]["rows"]
    assert (r["resolved"], r["finalized"], float(r["rate_pct"])) == (1, 2, 50.0)
    scoped = {o["conversation_id"] for o in await rows(shop, "select conversation_id from outcomes where in_scope")}
    assert scoped == {solved, gave_up}


async def test_a_capped_resolution_still_counts_as_solved(shop, sandbox):
    async with tenant_tx(shop) as conn:
        await conn.execute("""update tenants set settings = settings || '{"monthly_cap_usd": 0}' where id=%s""", (shop,))
    await chat(shop, "Do gift cards expire?")
    await finalize_due(shop, now=dt.datetime.now(dt.UTC) + dt.timedelta(hours=80))
    [r] = (await run(shop, 30, ["verified_resolution_rate"]))["metrics"]["verified_resolution_rate"]["rows"]
    assert r["resolved"] == 1
