"""Personal data reaches a model only as tokens, and a card number is never kept."""

from __future__ import annotations

import json

import pytest

from cairn.channels.message import Attachment, ChannelInfo, CustomerRef, Message
from cairn.channels.service import start_conversation
from cairn.db.core import tenant_tx
from cairn.engine.orchestrator import handle_message
from cairn.llm.gateway import ModelGateway
from cairn.security.pii import Tokenizer, find_pii, mask_obj, mask_text, redact_cards

from .helpers import new_conversation, one, rows, say

MAYA = "maya.chen@example.com"
SAM = "sam.patel@example.com"
RIDGE = "18 Ridge Rd, Boulder, CO 80302"
CARD = "4242 4242 4242 4242"


@pytest.fixture
def prompts(monkeypatch):
    """Everything sent to a model, by step."""
    seen: list[tuple[str, str]] = []
    run = ModelGateway.run

    async def spy(self, call):
        seen.append((call.step, call.prompt))
        return await run(self, call)
    monkeypatch.setattr(ModelGateway, "run", spy)
    return seen


# ------------------------------------------------------------------ prompts

async def test_no_model_sees_the_customers_personal_data(acme, sandbox, prompts):
    cid, cust = await start_conversation(acme, "web", CustomerRef(email=SAM, name="Sam Patel", phone="+1 303 555 0142",
                                                                  verified=True))
    await say(acme, cid, "Change the address on order A1005 to 22 Pine St, Denver, CO 80203. "
                         "I'm Sam Patel, call me on 303-555-0142", SAM)
    res = await say(acme, cid, "yes", SAM)
    assert "22 Pine St, Denver, CO 80203" in res.reply, "the customer still sees real values"
    from cairn.memory.store import remember
    from cairn.outcomes.engine import close_conversation

    await close_conversation(acme, cid)
    assert await remember(acme, cid) > 0
    assert {s for s, _ in prompts} >= {"triage", "plan", "draft", "supervisor", "summarize"}
    for step, prompt in prompts:
        for secret in (SAM, "22 Pine St", "Sam Patel", "303-555-0142", "18 Ridge Rd"):
            assert secret not in prompt, f"{step} saw {secret}"


async def test_card_numbers_are_removed_before_anything_is_stored(acme, sandbox, prompts):
    cid = await new_conversation(acme, MAYA)
    msg = Message(tenant_id=str(acme), channel=ChannelInfo(type="email", envelope={"subject": f"card {CARD}"}),
                  customer=CustomerRef(email=MAYA, verified=True),
                  content=f"Refund A1001 to {CARD.replace(' ', '-')} please",
                  attachments=[Attachment(filename=f"{CARD}.png", content_type="image/png", size=9)])
    res = await handle_message(msg, cid)
    assert "A1001" in res.reply
    async with tenant_tx(acme) as conn:
        for table in ("messages", "checkpoints", "turn_traces", "tool_calls", "conversations", "rule_decisions"):
            cur = await conn.execute(f"select 1 from {table} t where t::text ~ '4242[ -]?4242'")
            assert await cur.fetchone() is None, table
    assert not any("4242" in p for _, p in prompts)
    stored = await one(acme, "select content from messages where conversation_id=%s and role='customer'", (cid,))
    assert "[card number removed]" in stored["content"]


def test_card_detection():
    for text in ("4242424242424242", "4242 4242 4242 4242", "4242-4242-4242-4242", "4242.4242.4242.4242",
                 "order 1234 4242 4242 4242 4242 thanks", "amex 3782 822463 10005", "card4242424242424242now"):
        assert "[card number removed]" in redact_cards(text) and "4242" not in redact_cards(text), text
    for text in ("order A1001", "4242 4242 4242 4243", "call 303-555-0142 or 303-555-0143",
                 "3f2504e0-4f89-41d3-9a0c-0305e82c3301"):
        assert redact_cards(text) == text


# ------------------------------------------------------------- unverified

async def test_an_unverified_customer_gets_the_status_and_nothing_personal(acme, sandbox, prompts):
    cid = await new_conversation(acme)
    res = await say(acme, cid, "Where is my order A1002?")
    assert "shipped" in res.reply and "1Z84A0F20398" in res.reply
    everything = res.reply + json.dumps(prompts)
    for private in ("Ridge", MAYA, "Ridgeline Bottle", "42.5"):
        assert private not in everything, private


async def test_a_verified_customer_does_not_see_someone_elses_order(acme, sandbox, prompts):
    cid = await new_conversation(acme, MAYA)
    res = await say(acme, cid, "Where is my order A1005?", MAYA)
    assert "Sleeping Bag" not in res.reply + json.dumps(prompts)


@pytest.mark.parametrize("leak", ["It ships to 18 Ridge Rd, Boulder.", "It ships to 18 ridge rd boulder",
                                  "That's the Ridgeline Bottle order."])
async def test_a_reply_with_withheld_details_is_blocked(acme, sandbox, leak):
    cid = await new_conversation(acme)
    res = await say(acme, cid, "Where is order A1002 going?", inject={"drafts": [leak] * 3})
    assert res.action in ("blocked", "escalate") and leak not in res.reply
    v = await one(acme, "select reason_code from supervisor_verdicts where conversation_id=%s", (cid,))
    assert v["reason_code"] == "pii_leak"


async def test_the_owner_may_hear_their_own_address(acme, sandbox):
    cid = await new_conversation(acme, MAYA)
    await say(acme, cid, "Where is my order A1002?", MAYA)
    reply = f"Order A1002 is on its way to {RIDGE}."
    res = await say(acme, cid, "Where is order A1002 going?", MAYA, inject={"drafts": [reply]})
    assert res.reply == reply


# ------------------------------------------------------------------- ids

def test_ids_survive_masking_and_tokenizing():
    chunk = "3f2504e0-4f89-41d3-9a0c-303555014212"   # its last group reads as a phone number
    split = "12345678-1234-4123-8123-456789012345"
    for value in (chunk, split):
        assert find_pii(f"see {value}") == [] and mask_text(value) == value
        assert Tokenizer().protect(value) == value
    row = {"refund_id": "3035550142", "chunk_id": chunk, "note": "call 303-555-0142"}
    assert mask_obj(row) == {"refund_id": "3035550142", "chunk_id": chunk, "note": "call [PHONE •••42]"}


async def test_a_policy_answer_can_cite_a_chunk_whose_id_looks_like_a_phone_number(acme, sandbox):
    # Only the id's shape matters here, so give a real chunk an awkward one.
    odd = "3f2504e0-4f89-41d3-9a0c-303555014299"
    async with tenant_tx(acme) as conn:
        c = await (await conn.execute("select id from knowledge_chunks where content ilike %s limit 1",
                                      ("%free on orders over $75%",))).fetchone()
        await conn.execute("update knowledge_chunks set id=%s where id=%s", (odd, c["id"]))
    try:
        cid = await new_conversation(acme)
        res = await say(acme, cid, "Is shipping free?")
        assert res.citations[0]["chunk_id"] == odd
    finally:
        async with tenant_tx(acme) as conn:
            await conn.execute("update knowledge_chunks set id=%s where id=%s", (c["id"], odd))


def test_addresses_are_found_and_ordinary_numbers_are_not():
    for text in (RIDGE, "22 Pine St", "please use 22 pine st, denver, co 80203", "1600 Pennsylvania Avenue NW",
                 "9 Elm Ave Apt 4, Austin, TX 78701", "PO Box 1234"):
        assert any(k == "ADDRESS" for k, _ in find_pii(text)), text
    for text in ("5-10 business days", "I waited 10 days to find a way", "30 days of delivery", "2 packs, 3 bottles",
                 "a Trailhead 40L Pack", "Orders over $75 ship free. Drive safely"):
        assert find_pii(text) == [], text


def test_a_forged_token_reveals_nothing():
    tok = Tokenizer()
    tok.know("EMAIL", MAYA)
    assert tok.reveal(tok.protect("send it to [EMAIL_1]")) != f"send it to {MAYA}"
    assert tok.reveal(tok.protect(f"I'm {MAYA}")) == f"I'm {MAYA}"


# --------------------------------------------------------------- the console

async def test_trace_views_mask_tool_calls(client, acme, sandbox):
    cid = await new_conversation(acme, MAYA)
    res = await say(acme, cid, "Where is my order A1002?", MAYA)
    for url in (f"/api/turns/{res.turn_id}", f"/api/conversations/{cid}"):
        data = (await client.get(url)).json()
        turn = data if "trail" in data else data["turns"][0]
        calls = turn["trail"]["tool_calls"]
        assert calls[0]["output"]["order_id"] == "A1002"
        raw = json.dumps(turn["trail"])
        assert MAYA not in raw and "Ridge Rd" not in raw


async def test_traces_mask_the_customers_name(acme, sandbox):
    cid, _ = await start_conversation(acme, "web", CustomerRef(email="ana.silva@example.com", name="Ana Silva",
                                                               verified=True))
    await say(acme, cid, "Ana Silva here, is shipping free?", "ana.silva@example.com")
    raw = json.dumps(await rows(acme, "select input, output from turn_traces where conversation_id=%s", (cid,)))
    assert "Ana Silva" not in raw and "[NAME]" in raw
