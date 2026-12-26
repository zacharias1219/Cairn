"""Knowledge that people can correct, and articles drafted from what the team had to answer (F6, F11).

Harmful results: a wrong edit that cannot be undone, an edit that silently overwrites a colleague's, and a draft that
publishes itself or carries one customer's details."""

from __future__ import annotations

import uuid

import pytest

from cairn.db.core import tenant_tx
from cairn.engine import handoff
from cairn.knowledge import drafts
from cairn.knowledge.store import search
from cairn.outcomes.engine import close_conversation
from cairn.security.pii import find_pii

from .helpers import new_conversation, one, rows, say

SOURCE = {"title": "Parking", "content": "## Parking\n\nParking at our Boulder shop is free for two hours.", "owner": "Ops"}


@pytest.fixture
async def source(client):
    sid = (await client.post("/api/knowledge", json=SOURCE)).json()["id"]
    yield sid
    await client.delete(f"/api/knowledge/{sid}")


async def test_an_edit_can_be_compared_and_undone_exactly(client, acme, source):
    changed = {**SOURCE, "content": SOURCE["content"].replace("two hours", "ten minutes"), "note": "New landlord"}
    r = await client.put(f"/api/knowledge/{source}", json=changed)
    assert r.status_code == 200 and r.json()["version"] == 2
    versions = (await client.get(f"/api/knowledge/{source}/versions")).json()["items"]
    assert [(v["version"], v["note"]) for v in versions] == [(2, "New landlord"), (1, None)]
    assert versions[0]["changed_by"], "someone is named"
    diff = (await client.get(f"/api/knowledge/{source}/versions/2")).json()["diff"]
    assert "-Parking at our Boulder shop is free for two hours." in diff
    assert "+Parking at our Boulder shop is free for ten minutes." in diff

    r = await client.post(f"/api/knowledge/{source}/rollback", json={"version": 1})
    assert r.status_code == 200 and r.json()["version"] == 3 and r.json()["content"] == SOURCE["content"]
    async with tenant_tx(acme) as conn:
        hits = await search(conn, "parking at the shop")
    assert "two hours" in hits[0].content and not any("ten minutes" in h.content for h in hits), "the agent reads it too"
    assert len((await client.get(f"/api/knowledge/{source}/versions")).json()["items"]) == 3, "history is never rewritten"


async def test_going_back_does_not_make_an_old_text_look_freshly_reviewed(client, acme, source):
    await rows(acme, "update knowledge_sources set reviewed_at = now() - interval '200 days' where id=%s returning id", (source,))
    await rows(acme, "update knowledge_versions set reviewed_at = now() - interval '200 days' where source_id=%s returning id",
               (source,))
    await client.put(f"/api/knowledge/{source}", json={**SOURCE, "content": "Parking costs one dollar."})
    assert not await stale(client, source)
    await client.post(f"/api/knowledge/{source}/rollback", json={"version": 1})
    assert await stale(client, source)


async def stale(client, sid) -> bool:
    return next(s["stale"] for s in (await client.get("/api/knowledge")).json()["items"] if s["id"] == sid)


async def test_two_people_editing_at_once_do_not_overwrite_each_other(client, source):
    first = await client.put(f"/api/knowledge/{source}", json={**SOURCE, "owner": "Ana", "base_version": 1})
    second = await client.put(f"/api/knowledge/{source}", json={**SOURCE, "owner": "Ben", "base_version": 1})
    assert (first.status_code, second.status_code) == (200, 409)


async def test_unknown_sources_and_versions_are_not_found(client, source):
    ghost = uuid.uuid4()
    assert (await client.put(f"/api/knowledge/{ghost}", json=SOURCE)).status_code == 404
    assert (await client.post(f"/api/knowledge/{ghost}/review")).status_code == 404
    assert (await client.delete(f"/api/knowledge/{ghost}")).status_code == 404
    assert (await client.get(f"/api/knowledge/{source}/versions/9")).status_code == 404
    assert (await client.post(f"/api/knowledge/{source}/rollback", json={"version": 9})).status_code == 404


# -------------------------------------------------------------------- drafts

@pytest.fixture
async def shop(database):
    from cairn.tenancy import provision_demo

    return await provision_demo(f"kb-{uuid.uuid4().hex[:8]}")


async def answered_by_a_person(tid, question: str, answer: str, email: str | None = None) -> uuid.UUID:
    cid = await new_conversation(tid, email)
    await say(tid, cid, question, email)
    await say(tid, cid, "Let me talk to a human please", email)
    await handoff.human_reply(tid, cid, answer, "Robin Vale")
    await close_conversation(tid, cid)
    return cid


QUESTION = "Do you sponsor local running clubs?"
ANSWER = "Hi! Yes, we sponsor running clubs with at least ten members. Clubs apply every March through the shop."


async def test_what_a_person_answered_becomes_a_draft_and_nothing_more(shop, sandbox):
    cid = await answered_by_a_person(shop, QUESTION, ANSWER)
    before = await rows(shop, "select id from knowledge_sources")
    assert await drafts.collect(shop) == 1
    d = await one(shop, "select * from article_drafts")
    assert d["status"] == "pending" and d["conversation_id"] == cid
    assert "running clubs" in d["title"] and "at least ten members" in d["content"]
    assert await rows(shop, "select id from knowledge_sources") == before, "a person approves first"
    assert await drafts.collect(shop) == 0, "once per conversation"


async def test_no_draft_carries_a_customers_details(shop, sandbox):
    email = f"q{uuid.uuid4().hex[:8]}@example.com"
    async with tenant_tx(shop) as conn:
        await conn.execute("insert into customers (tenant_id, email, display_name) values (%s,%s,'Zebulon Quill')", (shop, email))
    await answered_by_a_person(
        shop, f"Do you sponsor local running clubs? I'm Zebulon Quill, {email}",
        f"Dear Zebulon, yes, we sponsor running clubs with ten members. I wrote to {email} about order A1002. "
        "Zebulon Quill can call 303-555-0143. Clubs apply every March.", email)
    assert await drafts.collect(shop) == 1
    d = await one(shop, "select title, question, content from article_drafts")
    text = " ".join(d.values())
    assert not find_pii(text) and not [x for x in ("Zebulon", "Quill", "A1002", "Robin", "wrote to") if x in text]
    assert "Clubs apply every March" in d["content"]


async def test_what_a_source_already_covers_is_not_drafted(shop, sandbox):
    await answered_by_a_person(shop, "Do gift cards expire?", "No, our gift cards never expire at all, so take your time.")
    assert await drafts.collect(shop) == 0 and not await rows(shop, "select 1 from article_drafts where status='pending'")


async def test_the_same_question_is_drafted_once_even_after_a_no(shop, sandbox):
    await answered_by_a_person(shop, QUESTION, ANSWER)
    assert await drafts.collect(shop) == 1
    async with tenant_tx(shop) as conn:
        await conn.execute("update article_drafts set status='rejected'")
    await answered_by_a_person(shop, "Do you sponsor running clubs?", ANSWER)
    assert await drafts.collect(shop) == 0


async def test_nobody_answered_or_only_a_courtesy_gives_no_draft(shop, sandbox):
    await answered_by_a_person(shop, QUESTION, "Thanks, on it!")
    cid = await new_conversation(shop)
    await say(shop, cid, "Do you sponsor climbing walls?")
    await close_conversation(shop, cid)
    assert await drafts.collect(shop) == 0


async def test_a_reviewer_approves_with_an_owner_and_the_agent_then_answers(client, acme, sandbox):
    await answered_by_a_person(acme, "Do you repair broken zippers?",
                               "Yes, we repair broken zippers for fifteen dollars. It takes about a week.")
    await answered_by_a_person(acme, "Do you host birthday parties?", "Yes, birthday parties can be booked on Sundays at noon.")
    await drafts.collect(acme)
    items = (await client.get("/api/knowledge/drafts")).json()["items"]
    zip_, party = (next(d for d in items if w in d["title"]) for w in ("zippers", "birthday"))

    r = await client.post(f"/api/knowledge/drafts/{zip_['id']}/approve", json={})
    assert r.status_code == 422, "someone has to own it"
    r = await client.post(f"/api/knowledge/drafts/{zip_['id']}/approve", json={"owner": "Repairs", "review_interval_days": 30})
    assert r.status_code == 200, r.text
    source = await one(acme, "select * from knowledge_sources where id=%s", (r.json()["source_id"],))
    assert source["owner"] == "Repairs" and source["review_interval_days"] == 30 and source["version"] == 1
    cid = await new_conversation(acme)
    assert "fifteen dollars" in (await say(acme, cid, "Do you repair broken zippers?")).reply

    assert (await client.post(f"/api/knowledge/drafts/{party['id']}/reject", json={"note": "Not any more"})).status_code == 200
    for action in ("approve", "reject"):
        r = await client.post(f"/api/knowledge/drafts/{party['id']}/{action}", json={"owner": "Events"})
        assert r.status_code == 409, "decided once"
    decided = (await client.get("/api/knowledge/drafts?status=rejected")).json()["items"]
    assert [d["note"] for d in decided if d["id"] == party["id"]] == ["Not any more"]
    await client.delete(f"/api/knowledge/{source['id']}")
