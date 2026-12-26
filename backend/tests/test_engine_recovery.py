"""A turn that breaks or dies still ends: with a reply, or with a person."""

from __future__ import annotations

import asyncio

import pytest

from cairn.channels import delivery
from cairn.channels.email import parse_inbound
from cairn.channels.service import start_conversation
from cairn.db.core import tenant_tx
from cairn.engine import recovery
from cairn.engine.orchestrator import SimulatedCrash, handle_message
from cairn.jobs import worker
from cairn.supervisor import detectors

from .helpers import new_conversation, one, rows, say

MAYA = "maya.chen@example.com"


async def _age(tid, cid, seconds=600):
    """Pretend the crash happened a while ago."""
    async with tenant_tx(tid) as conn:
        await conn.execute("update checkpoints set created_at = created_at - make_interval(secs => %s) "
                           "where conversation_id=%s", (seconds, cid))


async def _crash(tid, cid, text, step, email=MAYA):
    with pytest.raises(SimulatedCrash):
        await say(tid, cid, text, email, inject={"crash_after": step})


# --------------------------------------------------------- unexpected errors

async def test_a_step_that_breaks_goes_to_a_person_and_is_on_the_trail(acme, sandbox, monkeypatch):
    def broken(*a, **k):
        raise KeyError("boom")
    monkeypatch.setattr(detectors, "check_tone", broken)
    cid = await new_conversation(acme, MAYA)
    res = await say(acme, cid, "Where is my order A1002?", MAYA)
    assert res.action == "escalate" and "1Z84A0F20398" not in res.reply
    turn = await one(acme, "select status from turns where conversation_id=%s", (cid,))
    assert turn["status"] == "escalated"
    trace = await one(acme, "select summary, output from turn_traces where conversation_id=%s and kind='error'", (cid,))
    assert "supervise" in trace["summary"] and "KeyError" in str(trace["output"])
    h = await rows(acme, "select reason_code from handoffs where conversation_id=%s", (cid,))
    assert [x["reason_code"] for x in h] == ["internal_error"]


async def test_a_broken_live_connection_does_not_change_the_turn(acme, sandbox):
    from cairn.channels.message import ChannelInfo, Message

    async def dead_socket(_event):
        raise ConnectionError
    cid = await new_conversation(acme)
    res = await handle_message(Message(tenant_id=str(acme), channel=ChannelInfo(type="web"),
                                       content="Is shipping free?"), cid, emit=dead_socket)
    assert res.action == "reply"


# ----------------------------------------------------------------- the sweep

async def test_the_worker_finishes_an_interrupted_turn(acme, sandbox, monkeypatch):
    heard = []

    def live(conversation_id):
        async def emit(event):
            heard.append((str(conversation_id), event))
        return emit
    monkeypatch.setattr(delivery, "LIVE", live)
    cid = await new_conversation(acme, MAYA)
    await _crash(acme, cid, "Where is my order A1002?", "act")
    await recovery.resume_interrupted(acme)
    assert (await one(acme, "select status from turns where conversation_id=%s", (cid,)))["status"] == "running", \
        "a turn that was active a moment ago is left alone"
    await _age(acme, cid)
    worker.load()
    await worker.periodic({}, now=0.0)
    assert (await one(acme, "select status from turns where conversation_id=%s", (cid,)))["status"] == "completed"
    replies = [e for c, e in heard if c == str(cid) and e["type"] == "reply"]
    assert len(replies) == 1 and "1Z84A0F20398" in replies[0]["text"]
    await recovery.resume_interrupted(acme)
    msgs = await rows(acme, "select 1 from messages where conversation_id=%s and role='agent'", (cid,))
    assert len(msgs) == 1


async def test_a_resumed_email_reply_is_sent(acme, sandbox):
    worker.load()
    raw = (b"From: maya.chen@example.com\r\nTo: support@acme.example\r\nSubject: Shipping\r\n"
           b"Message-ID: <resume1@example.com>\r\n\r\nIs shipping free?\r\n")
    msg = parse_inbound(raw, str(acme))
    cid, _ = await start_conversation(acme, "email", None, external_thread_id="<resume1@example.com>")
    with pytest.raises(SimulatedCrash):
        await handle_message(msg, cid, inject={"crash_after": "draft"})
    await _age(acme, cid)
    await recovery.resume_interrupted(acme)
    await worker.run_pending()
    sent = await rows(acme, "select body from outbox_emails where conversation_id=%s", (cid,))
    assert len(sent) == 1 and "$75" in sent[0]["body"]


async def test_two_processes_never_run_the_same_turn(acme, sandbox):
    from cairn.db.locks import exclusive

    cid = await new_conversation(acme, MAYA)
    await _crash(acme, cid, "Where is my order A1002?", "act")
    await _age(acme, cid)
    async with exclusive(f"conversation:{cid}"):  # the other process
        await asyncio.wait_for(recovery.resume_interrupted(acme), 5)
        assert (await one(acme, "select status from turns where conversation_id=%s", (cid,)))["status"] == "running"
    await recovery.resume_interrupted(acme)
    assert (await one(acme, "select status from turns where conversation_id=%s", (cid,)))["status"] == "completed"


async def test_a_new_message_waits_for_the_interrupted_one_to_finish(acme, sandbox):
    cid = await new_conversation(acme, MAYA)
    await say(acme, cid, "I'd like a refund for order A1001", MAYA)
    await _crash(acme, cid, "yes", "triage")
    res = await say(acme, cid, "Is shipping free?", MAYA)
    assert "$75" in res.reply and len(sandbox.refunds) == 1
    turns = await rows(acme, "select status from turns where conversation_id=%s order by seq", (cid,))
    assert [t["status"] for t in turns] == ["completed"] * 3


async def test_a_reply_already_stored_is_not_sent_again(acme, sandbox):
    """The process died after storing the reply but before noting that it had."""
    cid = await new_conversation(acme, MAYA)
    res = await say(acme, cid, "Where is my order A1002?", MAYA)
    async with tenant_tx(acme) as conn:
        await conn.execute("delete from checkpoints where turn_id=%s and step='respond'", (res.turn_id,))
    from cairn.engine.orchestrator import resume_turn

    again = await resume_turn(acme, res.turn_id)
    assert again.reply == res.reply
    msgs = await rows(acme, "select 1 from messages where conversation_id=%s and role='agent'", (cid,))
    assert len(msgs) == 1


async def test_a_turn_that_keeps_dying_is_handed_to_a_person(acme, sandbox, monkeypatch):
    from cairn.engine import orchestrator

    async def dies(ctx, state, trace):
        raise asyncio.CancelledError
    cid = await new_conversation(acme, MAYA)
    await _crash(acme, cid, "Where is my order A1002?", "act")
    monkeypatch.setitem(orchestrator.STEPS, "act", dies)
    for _ in range(recovery.MAX_RESUMES + 1):
        await _age(acme, cid)
        try:
            await recovery.resume_interrupted(acme)
        except asyncio.CancelledError:
            pass
    assert (await one(acme, "select status from turns where conversation_id=%s", (cid,)))["status"] == "escalated"
    h = await one(acme, "select reason_code from handoffs where conversation_id=%s", (cid,))
    assert h["reason_code"] == "interrupted"


async def test_a_turn_that_cannot_even_be_handed_over_stops_blocking_the_conversation(acme, sandbox, monkeypatch):
    from cairn.engine import orchestrator

    async def broken(ctx, state, trace):
        raise RuntimeError("handoffs are down")
    cid = await new_conversation(acme, MAYA)
    await _crash(acme, cid, "Where is my order A1002?", "act")
    with monkeypatch.context() as m:
        m.setitem(orchestrator.STEPS, "act", broken)
        m.setitem(orchestrator.STEPS, "escalate", broken)
        for _ in range(recovery.MAX_RESUMES + 3):
            await _age(acme, cid)
            await recovery.resume_interrupted(acme)
    assert (await one(acme, "select status from turns where conversation_id=%s", (cid,)))["status"] == "failed"
    assert (await say(acme, cid, "Is shipping free?", MAYA)).action == "reply"
