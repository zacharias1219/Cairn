"""Watching the agent in production: a weekly sample people read, and an alarm when interventions jump.

Harmful results: a sample somebody can steer or that quietly leaves conversations out, "no violations" claimed from
conversations nobody read, a jump nobody hears about, and an alarm that rings so often it is switched off."""

from __future__ import annotations

import datetime as dt
import json
import uuid

import pytest

from cairn.db.core import tenant_tx
from cairn.insights import monitoring
from cairn.jobs import housekeeping, worker
from cairn.jobs.handoff import signature

from .helpers import new_conversation, one, rows, say
from .test_handoff import desk, try_again_now  # noqa: F401 - the fixture is used by name

MONDAY = dt.date.today() - dt.timedelta(days=dt.date.today().weekday())
LAST_WEEK = MONDAY - dt.timedelta(days=7)


@pytest.fixture
async def shop(database):
    from cairn.tenancy import provision_demo

    return await provision_demo(f"mon-{uuid.uuid4().hex[:8]}")


async def past_conversations(tid, n: int, when: dt.datetime, *, turns: int = 1, reason: str | None = None,
                             test: bool = False) -> list[uuid.UUID]:
    """History, written directly: a month of real chats would take a month."""
    ids = []
    async with tenant_tx(tid) as conn:
        for _ in range(n):
            cid = uuid.uuid4()
            ids.append(cid)
            await conn.execute("insert into conversations (id, tenant_id, channel, is_test, started_at, last_activity_at) "
                               "values (%s,%s,'web',%s,%s,%s)", (cid, tid, test, when, when))
            for seq in range(turns):
                t = uuid.uuid4()
                await conn.execute("insert into turns (id, tenant_id, conversation_id, seq, status, started_at) "
                                   "values (%s,%s,%s,%s,'completed',%s)", (t, tid, cid, seq + 1, when))
                await conn.execute("insert into messages (tenant_id, conversation_id, turn_id, role, channel, content, "
                                   "created_at) values (%s,%s,%s,'agent','web','Hello',%s)", (tid, cid, t, when))
                await conn.execute(
                    "insert into supervisor_verdicts (tenant_id, conversation_id, turn_id, attempt, verdict, reason_code, "
                    "created_at) values (%s,%s,%s,1,%s,%s,%s)",
                    (tid, cid, t, "revise" if reason else "approve", reason or "approved", when))
    return ids


def at(day: dt.date, hour: int = 12) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(hour), dt.UTC)


# ------------------------------------------------------------- weekly review

async def test_a_hundred_conversations_of_last_week_are_drawn_once(shop):
    last = {*await past_conversations(shop, 130, at(LAST_WEEK + dt.timedelta(days=2)))}
    await past_conversations(shop, 5, at(LAST_WEEK - dt.timedelta(days=1)))
    tests = await past_conversations(shop, 5, at(LAST_WEEK), test=True)
    await monitoring.draw_sample(shop)
    drawn = [r["conversation_id"] for r in await rows(shop, "select * from review_samples")]
    assert len(drawn) == len(set(drawn)) == 100 and set(drawn) <= last and not set(drawn) & {*tests}
    await monitoring.draw_sample(shop)
    assert {r["conversation_id"] for r in await rows(shop, "select * from review_samples")} == set(drawn)


async def test_a_quiet_week_is_reviewed_whole(shop):
    few = await past_conversations(shop, 7, at(LAST_WEEK + dt.timedelta(days=6), 23))
    await monitoring.draw_sample(shop)
    assert {r["conversation_id"] for r in await rows(shop, "select * from review_samples")} == {*few}


async def test_rates_come_only_from_what_a_person_has_read(client, acme):
    await past_conversations(acme, 4, at(LAST_WEEK), turns=5)
    await monitoring.draw_sample(acme)
    page = (await client.get("/api/reviews")).json()
    assert page["week"] == LAST_WEEK.isoformat() and page["summary"]["sampled"] >= 4
    assert page["summary"]["reviewed"] == 0 and page["summary"]["soft_policy_rate_pct"] is None
    mine = [i for i in page["items"] if i["replies"] == 5][:2]
    url = f"/api/reviews/{mine[0]['id']}"
    assert (await client.post(url, json={"hard_rule_violations": 0, "soft_policy_violations": 6})).status_code == 422
    assert (await client.post(url, json={"soft_policy_violations": 1})).status_code == 422, "both must be answered"
    assert (await client.post(url, json={"hard_rule_violations": 0, "soft_policy_violations": 1,
                                         "note": "Tone"})).status_code == 200
    await client.post(f"/api/reviews/{mine[1]['id']}", json={"hard_rule_violations": 0, "soft_policy_violations": 0})
    s = (await client.get(f"/api/reviews?week={LAST_WEEK}")).json()["summary"]
    assert (s["reviewed"], s["replies"], s["soft_policy_violations"]) == (2, 10, 1)
    assert s["soft_policy_rate_pct"] == 10.0 and s["hard_rule_rate_pct"] == 0
    assert 20 < s["hard_rule_rate_at_most_pct"] < 40, "nothing found in ten replies does not prove it never happens"
    assert (await client.post(f"/api/reviews/{uuid.uuid4()}", json={"hard_rule_violations": 0,
                                                                    "soft_policy_violations": 0})).status_code == 404


async def test_a_hard_rule_violation_found_by_a_reviewer_raises_an_alert(client, acme):
    await past_conversations(acme, 1, at(LAST_WEEK), turns=2)
    await monitoring.draw_sample(acme)
    sample = (await client.get("/api/reviews")).json()["items"][0]
    for _ in range(2):  # saving again must not ring again
        await client.post(f"/api/reviews/{sample['id']}", json={"hard_rule_violations": 1, "soft_policy_violations": 0})
    alerts = (await client.get("/api/alerts")).json()["items"]
    assert [a["kind"] for a in alerts if a["key"] == sample["conversation_id"]] == ["hard_rule_violation"]


async def test_a_reviewed_sample_outlives_its_conversation(shop):
    [cid] = await past_conversations(shop, 1, at(LAST_WEEK))
    await monitoring.draw_sample(shop)
    await rows(shop, "update review_samples set hard_rule_violations=0, soft_policy_violations=0, reviewed_at=now() returning id")
    await rows(shop, "update conversations set last_activity_at = now() - interval '900 days' returning id")
    async with tenant_tx(shop) as conn:
        await conn.execute("""update tenants set settings = settings || '{"retention_days": 30}' where id=%s""", (shop,))
    await housekeeping.apply_retention(shop)
    assert not await rows(shop, "select 1 from conversations where id=%s", (cid,))
    assert (await one(shop, "select replies from review_samples where reviewed_at is not null"))["replies"] == 1


# ------------------------------------------------------------------- alerts

NOW = dt.datetime.now(dt.UTC)


async def history(tid, daily: int = 10, reason: str | None = None, daily_reason: int = 0) -> None:
    for d in range(2, 12):
        await past_conversations(tid, daily, NOW - dt.timedelta(days=d))
        if reason:
            await past_conversations(tid, daily_reason, NOW - dt.timedelta(days=d), reason=reason)


async def open_alerts(tid) -> list[dict]:
    return await rows(tid, "select * from alerts where acknowledged_at is null order by key")


async def test_a_sudden_jump_raises_one_alert_for_that_type(shop):
    await history(shop, reason="off_brand", daily_reason=2)
    await past_conversations(shop, 3, NOW - dt.timedelta(hours=2), reason="off_brand")      # as always
    await past_conversations(shop, 9, NOW - dt.timedelta(hours=2), reason="ungrounded")     # new
    await monitoring.watch_interventions(shop)
    [a] = await open_alerts(shop)
    assert (a["kind"], a["key"], a["observed"]) == ("intervention_spike", "ungrounded", 9)
    await monitoring.watch_interventions(shop)
    assert len(await open_alerts(shop)) == 1


async def test_more_customers_alone_are_no_reason_to_wake_anyone(shop):
    await history(shop, daily=8, reason="off_brand", daily_reason=2)
    await past_conversations(shop, 48, NOW - dt.timedelta(hours=3))
    await past_conversations(shop, 12, NOW - dt.timedelta(hours=3), reason="off_brand")  # still one in five
    await monitoring.watch_interventions(shop)
    assert await open_alerts(shop) == []


async def test_two_or_three_are_not_a_jump_and_neither_are_test_conversations(shop):
    await history(shop)
    await past_conversations(shop, 3, NOW - dt.timedelta(hours=1), reason="ungrounded")
    await past_conversations(shop, 30, NOW - dt.timedelta(hours=1), reason="off_brand", test=True)
    await monitoring.watch_interventions(shop)
    assert await open_alerts(shop) == []


@pytest.fixture
async def alert_address(client, desk):  # noqa: F811
    r = await client.put("/api/settings/alerts", json={"url": "https://pager.example.com/cairn"})
    assert r.status_code == 200, r.text
    yield r.json()["signing_secret"]
    await client.put("/api/settings/alerts", json={"url": None})


async def test_the_configured_address_is_called_signed_and_tried_again(client, acme, desk, alert_address):  # noqa: F811
    desk.status = 503
    async with tenant_tx(acme) as conn:
        aid = await monitoring.raise_alert(conn, acme, "intervention_spike", f"t{uuid.uuid4().hex[:6]}", 9, 1.5)
    await worker.run_pending()
    a = await one(acme, "select * from alerts where id=%s", (aid,))
    assert (a["delivery_status"], a["error"]) == ("queued", "HTTP 503")
    desk.status = 200
    await try_again_now(acme)
    assert (await one(acme, "select * from alerts where id=%s", (aid,)))["delivery_status"] == "delivered"
    r = [r for r in desk.requests if r.headers["host"] == "pager.example.com"][-1]
    body = json.loads(r.content)
    assert body["id"] == str(aid) and body["kind"] == "intervention_spike" and "9" in body["message"]
    sent_at = int(r.headers["x-cairn-signature"].split(",")[0][2:])
    assert r.headers["x-cairn-signature"] == signature(alert_address.encode(), r.content, sent_at)


async def test_the_address_must_be_public_and_its_secret_is_shown_once(client, acme, alert_address):
    r = await client.put("/api/settings/alerts", json={"url": "http://127.0.0.1/x"})
    assert r.status_code == 422
    shown = (await client.get("/api/settings/alerts")).json()
    assert shown["url"] == "https://pager.example.com/cairn" and "signing_secret" not in shown


async def test_without_an_address_the_alert_says_nobody_was_called(client, acme):
    key = f"n{uuid.uuid4().hex[:6]}"
    async with tenant_tx(acme) as conn:
        await monitoring.raise_alert(conn, acme, "intervention_spike", key, 9, 1.5)
    await worker.run_pending()
    page = (await client.get("/api/alerts")).json()
    a = next(a for a in page["items"] if a["key"] == key)
    assert a["delivery_status"] == "not configured" and page["open"] >= 1
    assert (await client.post(f"/api/alerts/{a['id']}/ack")).status_code == 200
    first = await one(acme, "select * from alerts where id=%s", (a["id"],))
    assert first["acknowledged_at"] and first["approver_label"]
    assert (await client.post(f"/api/alerts/{a['id']}/ack")).status_code == 200
    assert await one(acme, "select * from alerts where id=%s", (a["id"],)) == first
    assert key not in {x["key"] for x in (await client.get("/api/alerts")).json()["items"]}
    assert key in {x["key"] for x in (await client.get("/api/alerts?all=true")).json()["items"]}


async def test_a_real_conversation_counts(shop, sandbox):
    """The history above is written by hand; make sure the engine writes the same shape."""
    cid = await new_conversation(shop)
    await say(shop, cid, "Do gift cards expire?", inject={"drafts": ["Read the policy, it's all there."]})
    async with tenant_tx(shop) as conn:
        found = await monitoring.interventions(conn, NOW - dt.timedelta(hours=1), dt.datetime.now(dt.UTC))
    assert found["replies"] == 1 and sum(found["by_type"].values()) == 1
