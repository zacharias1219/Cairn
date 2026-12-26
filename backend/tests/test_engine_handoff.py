"""Once a person has the conversation, the AI stays out of it until they give it back."""

from __future__ import annotations

import pytest

from cairn.channels import delivery
from cairn.channels.email import parse_inbound
from cairn.channels.service import start_conversation
from cairn.engine import handoff
from cairn.engine.orchestrator import handle_message
from cairn.jobs import worker

from .helpers import new_conversation, one, rows, say

MAYA = "maya.chen@example.com"


async def _escalated(tid, email=None):
    cid = await new_conversation(tid, email)
    assert (await say(tid, cid, "Let me talk to a human", email)).action == "escalate"
    return cid


async def test_the_ai_stays_silent_after_a_handover(acme, sandbox):
    cid = await _escalated(acme)
    first = await say(acme, cid, "Is shipping free?")
    second = await say(acme, cid, "Hello? Anyone?")
    assert first.action == second.action == "held"
    assert "added your message" in first.reply and "$75" not in first.reply
    assert second.reply == "", "the customer is told once, not after every message"
    msgs = await rows(acme, "select role, content from messages where conversation_id=%s order by created_at", (cid,))
    assert [m["content"] for m in msgs if m["role"] == "customer"][-2:] == ["Is shipping free?", "Hello? Anyone?"]
    assert (await one(acme, "select status from conversations where id=%s", (cid,)))["status"] == "escalated"
    assert (await one(acme, "select count(*) as n from handoffs where conversation_id=%s", (cid,)))["n"] == 1


async def test_a_held_message_never_runs_an_action(acme, sandbox):
    cid = await new_conversation(acme, MAYA)
    await say(acme, cid, "I'd like a refund for order A1001", MAYA)
    await say(acme, cid, "I'm calling my lawyer", MAYA)
    await say(acme, cid, "yes", MAYA)
    assert not sandbox.refunds


async def test_a_released_conversation_is_answered_again(acme, sandbox):
    cid = await _escalated(acme)
    await say(acme, cid, "Is shipping free?")
    await handoff.release(acme, cid)
    assert "$75" in (await say(acme, cid, "Is shipping free?")).reply
    with pytest.raises(handoff.HandoffError):
        await handoff.release(acme, cid)


async def test_a_persons_reply_is_stored_and_shown_live(acme, sandbox, monkeypatch):
    heard = []

    def live(conversation_id):
        async def emit(event):
            heard.append((conversation_id, event))
        return emit
    monkeypatch.setattr(delivery, "LIVE", live)
    cid = await _escalated(acme)
    m = await handoff.human_reply(acme, cid, "Hi, Riley here. I'm looking into it.", "Riley")
    row = await one(acme, "select role, content, metadata from messages where id=%s", (m["id"],))
    assert row["role"] == "human" and row["metadata"]["author"] == "Riley"
    assert heard == [(str(cid), {"type": "reply", "text": "Hi, Riley here. I'm looking into it.", "action": "human",
                                 "author": "Riley", "citations": [], "status": "escalated",
                                 "message_id": str(m["id"])})]


async def test_a_persons_reply_reaches_an_email_customer(acme, sandbox):
    worker.load()
    raw = (b"From: maya.chen@example.com\r\nTo: support@acme.example\r\nSubject: Help\r\n"
           b"Message-ID: <human1@example.com>\r\n\r\nLet me talk to a human\r\n")
    cid, _ = await start_conversation(acme, "email", None, external_thread_id="<human1@example.com>")
    await handle_message(parse_inbound(raw, str(acme)), cid)
    await handoff.human_reply(acme, cid, "Riley here, all sorted.", "Riley")
    await worker.run_pending()
    sent = await rows(acme, "select body, in_reply_to from outbox_emails where conversation_id=%s order by created_at",
                      (cid,))
    assert sent[-1]["body"].strip() == "Riley here, all sorted." and sent[-1]["in_reply_to"] == "<human1@example.com>"


async def test_stepping_in_takes_the_conversation_from_the_ai(acme, sandbox):
    cid = await new_conversation(acme)
    await say(acme, cid, "Is shipping free?")
    await handoff.human_reply(acme, cid, "Riley here, happy to help.", "Riley")
    assert (await say(acme, cid, "And express?")).action == "held"


async def test_console_routes(client, acme, sandbox):
    cid = await _escalated(acme)
    r = await client.post(f"/api/conversations/{cid}/reply", json={"text": "Riley here."})
    assert r.status_code == 200 and r.json()["role"] == "human"
    r = await client.post(f"/api/conversations/{cid}/release")
    assert r.status_code == 200 and r.json()["status"] == "active"
    assert (await client.post(f"/api/conversations/{cid}/release")).status_code == 409
    assert (await client.post(f"/api/conversations/{acme}/release")).status_code == 404
    assert (await client.post(f"/api/conversations/{cid}/reply", json={"text": "  "})).status_code == 422
    log = await rows(acme, "select action, actor_label from admin_audit where target=%s", (f"conversation:{cid}",))
    assert {a["action"] for a in log} == {"conversation.reply", "conversation.release"}
    assert {a["actor_label"] for a in log} == {"admin@acme.test"}


async def test_an_approved_action_after_a_handover_leaves_the_conversation_with_the_team(acme, sandbox):
    from cairn.engine import approvals

    sam = "sam.patel@example.com"
    cid = await new_conversation(acme, sam)
    await say(acme, cid, "I want a refund for order A1004", sam)
    call = (await say(acme, cid, "yes", sam)).approval
    await say(acme, cid, "Actually let me talk to a human", sam)
    done = await approvals.decide(acme, call["call_id"], approve=True, approver_id=None, approver_label="Riley")
    assert len(sandbox.refunds) == 1 and "refund of $249.00" in done.reply
    assert (await say(acme, cid, "Is shipping free?", sam)).action == "held"


async def test_an_interrupted_turn_does_not_talk_over_the_person_who_stepped_in(acme, sandbox):
    from cairn.engine.orchestrator import SimulatedCrash, resume_turn

    cid = await new_conversation(acme)
    with pytest.raises(SimulatedCrash):
        await say(acme, cid, "Is shipping free?", inject={"crash_after": "retrieve"})
    await handoff.human_reply(acme, cid, "Riley here, happy to help.", "Riley")
    turn = await one(acme, "select id from turns where conversation_id=%s", (cid,))
    assert (await resume_turn(acme, turn["id"])).action == "held"
    assert (await one(acme, "select status from conversations where id=%s", (cid,)))["status"] == "escalated"


async def test_a_card_number_typed_by_staff_is_not_kept_or_sent(acme, sandbox):
    cid = await _escalated(acme)
    m = await handoff.human_reply(acme, cid, "I see the card 4111 1111 1111 1111 on file", "Riley")
    kept = await one(acme, "select content from messages where id=%s", (m["id"],))
    assert "1111" not in m["content"] and "1111" not in kept["content"]
