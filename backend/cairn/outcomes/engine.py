"""The outcome engine (F9): a hard, auditable definition of "resolved".

Every conversation ends as resolved, escalated, abandoned or failed.
Resolved needs proof in the trail: an action that succeeded, an approved
answer that cites a source, or an order the agent looked up and reported on.

A resolution is verified only after the re-contact window passes with no
repeat contact on the same issue and no negative customer signal. A
background job finalizes outcomes after the window closes, never at the
moment a chat ends. Each outcome stores the evidence behind it.
"""

from __future__ import annotations

import datetime as dt
import re
import uuid
from decimal import Decimal

from psycopg import AsyncConnection

from cairn.db.core import Jsonb, fetch_all, fetch_one, tenant_tx
from cairn.db.locks import exclusive
from cairn.engine.config import load_config
from cairn.outcomes import billing
from cairn.outcomes.issues import IN_SCOPE, SMALL_TALK, named, same_issue

DEFAULT_WINDOW_HOURS = 72
_UNSURE = re.compile(r"\b(?:not (?:entirely |completely |quite )?(?:certain|sure)|unsure|rather not guess)\b", re.I)
# What a call returned that is worth keeping: which record it read, or the receipt of what it did.
# The order or account itself is live data and stays in the shop.
_REFERENCE = ("order_id", "subscription_id")
_RECEIPT = (*_REFERENCE, "refund_id", "credit_id", "amount", "status")


# ------------------------------------------------------------------ evidence

async def _signals(conn: AsyncConnection, conversation_id) -> list[dict]:
    return [{"kind": s["kind"], "value": s["value"], "at": s["created_at"]} for s in await fetch_all(
        conn, "select kind, value, created_at from customer_signals where conversation_id=%s order by created_at",
        (conversation_id,))]


async def _classify(conn: AsyncConnection, conv: dict) -> tuple[str, dict]:
    """The conversation's type and the evidence for it."""
    cid = (conv["id"],)
    turns = await fetch_all(conn, """
        select t.id, t.status, t.intent, t.final_action, t.final_verdict, t.approval_call_id, m.content, m.metadata
        from turns t left join messages m on m.id = t.reply_message_id where t.conversation_id=%s order by t.seq""", cid)
    calls = await fetch_all(conn, """
        select c.*, coalesce(t.is_write, false) as is_write from tool_calls c left join tools t on t.name = c.tool_name
        where c.conversation_id=%s order by c.created_at""", cid)
    verdicts = await fetch_all(conn, "select verdict, reason_code from supervisor_verdicts "
                                     "where conversation_id=%s order by created_at", cid)
    proof, problem = _proof(turns, calls)
    evidence = {
        "turns": len(turns),
        "intent": conv["intent"],
        "in_scope": any(t["intent"] in IN_SCOPE for t in turns),
        "proof": proof,
        "unresolved_because": problem,
        "tool_results": [{"tool": c["tool_name"], "status": c["status"], "call_id": c["id"],
                          "result": {k: v for k, v in (c["output"] or {}).items()
                                     if k in (_RECEIPT if c["is_write"] else _REFERENCE)},
                          "approver": c["approver_label"], "at": c["created_at"]} for c in calls],
        "supervisor": {
            "verdicts": len(verdicts),
            "final": verdicts[-1]["verdict"] if verdicts else None,
            "interventions": [{"verdict": v["verdict"], "reason": v["reason_code"]} for v in verdicts
                              if v["verdict"] != "approve"],
        },
        "signals": await _signals(conn, conv["id"]),
    }
    state = conv["state"] or {}
    if conv["status"] == "escalated" or any(t["final_action"] == "escalate" for t in turns):
        evidence.update(proof=None, unresolved_because="a person took over")
        return "escalated", evidence
    if state.get("pending_action") or state.get("pending_approval") or state.get("awaiting"):
        evidence.update(proof=None, unresolved_because="the customer or the team still had to answer")
        return "abandoned", evidence
    if proof:
        return "resolved", evidence
    failed = any(t["status"] == "failed" for t in turns) or any(
        c["status"] in ("failed", "unknown", "refused", "denied") for c in calls)
    return "failed" if failed else "abandoned", evidence


def _proof(turns: list[dict], calls: list[dict]) -> tuple[dict | None, str | None]:
    """What shows the last thing the customer asked for was done, or why nothing does."""
    asked = [t for t in turns if t["intent"] not in SMALL_TALK and t["final_action"] != "held"]
    if not asked:
        return None, "nothing was asked"
    writes = {}
    for c in calls:
        if c["is_write"]:
            writes[c["tool_name"]] = c  # the latest attempt at each action
    undone = [c for c in writes.values() if c["status"] != "succeeded"]
    if undone:
        return None, f"{undone[0]['tool_name']} ended as {undone[0]['status']}"
    t = asked[-1]
    if t["final_action"] != "reply" or t["final_verdict"] != "approve":
        return None, "the last question got no approved answer"
    mine = [c for c in calls if (c["turn_id"] == t["id"] or c["id"] == t["approval_call_id"]) and c["status"] == "succeeded"]
    for c in mine:
        if c["is_write"]:
            return {"kind": "action", "tool": c["tool_name"], "call_id": c["id"], "turn_id": t["id"]}, None
    if _UNSURE.search(t["content"] or ""):
        return None, "the answer said it was not certain"
    if t["intent"] == "order_status" and (found := [c for c in mine if c["tool_name"] == "lookup_order"]):
        return {"kind": "lookup", "tool": "lookup_order", "call_id": found[-1]["id"], "turn_id": t["id"]}, None
    if cites := (t["metadata"] or {}).get("citations"):
        return {"kind": "citation", "citations": cites, "turn_id": t["id"]}, None
    return None, "no action was taken and no source was cited"


# ------------------------------------------------------------ repeat contacts

async def on_customer_message(conn: AsyncConnection, conversation: dict) -> None:
    """A customer wrote. Someone who comes back to a closed conversation finds it open again.

    The outcome itself is judged later, from the trail this message leaves. Its row is locked here so
    it cannot be finalized while the message is being stored."""
    await conn.execute("select 1 from outcomes where conversation_id=%s and status='pending' for update",
                       (conversation["id"],))
    if conversation["ended_at"]:
        await conn.execute("update conversations set ended_at=null, end_reason=null, account_data_removed_at=null, "
                           "status = case when status='closed' then 'active' else status end where id=%s",
                           (conversation["id"],))


async def _repeat_contact(conn: AsyncConnection, o: dict) -> dict | None:
    """The first contact about the same issue inside the window, on any channel."""
    if o["evidence"].get("repeat_contact"):
        return o["evidence"]["repeat_contact"]
    contacts = await fetch_all(conn, """
        select t.conversation_id, c.customer_id, t.intent, t.issues, t.started_at, c.channel
        from turns t join conversations c on c.id = t.conversation_id
        where t.input_message_id is not null and t.started_at > %(from)s and t.started_at <= %(to)s
          and c.is_test = %(test)s and (t.conversation_id = %(conv)s or c.customer_id = %(cust)s or t.issues && %(named)s)
        order by t.started_at""",
        {"from": o["ended_at"], "to": o["window_ends_at"], "test": o["is_test"], "conv": o["conversation_id"],
         "cust": o["customer_id"], "named": sorted(named(o["issues"]))})
    for c in contacts:
        here = c["conversation_id"] == o["conversation_id"]
        if c["intent"] not in SMALL_TALK and same_issue(
                o["issues"], c["issues"], same_conversation=here,
                same_customer=o["customer_id"] is not None and c["customer_id"] == o["customer_id"]):
            return {"conversation_id": str(c["conversation_id"]), "channel": c["channel"], "issues": c["issues"],
                    "at": c["started_at"]}
    return None


# ------------------------------------------------------------------ lifecycle

def _window(cfg: dict) -> dt.timedelta:
    try:
        return dt.timedelta(hours=float(cfg.get("outcomes", {}).get("recontact_window_hours", DEFAULT_WINDOW_HOURS)))
    except (TypeError, ValueError, OverflowError):
        return dt.timedelta(hours=DEFAULT_WINDOW_HOURS)


async def _issues(conn: AsyncConnection, conversation_id) -> list[str]:
    rows = await fetch_all(conn, "select distinct unnest(issues) as i from turns where conversation_id=%s order by 1",
                           (conversation_id,))
    return [r["i"] for r in rows]


async def close_conversation(tenant_id: uuid.UUID, conversation_id: uuid.UUID, reason: str = "ended") -> dict | None:
    """End a conversation and record its outcome. One that was reopened is judged again while still pending."""
    # The same lock as a turn: a reply being written is part of what is judged.
    async with exclusive(f"conversation:{conversation_id}"), tenant_tx(tenant_id) as conn:
        conv = await fetch_one(conn, "select * from conversations where id=%s for update", (conversation_id,))
        if conv is None:
            return None
        before = await fetch_one(conn, "select * from outcomes where conversation_id=%s for update", (conversation_id,))
        ended = conv["last_activity_at"] or dt.datetime.now(dt.UTC)
        await conn.execute("update conversations set ended_at=coalesce(ended_at, %s), end_reason=coalesce(end_reason, %s), "
                           "status = case when status='escalated' then status else 'closed' end where id=%s",
                           (ended, reason, conversation_id))
        if before and (before["status"] == "final" or conv["ended_at"]):
            return before
        cfg, _ = await load_config(conn)
        typ, evidence = await _classify(conn, conv)
        if before and (repeat := await _repeat_contact(conn, before)):
            evidence["repeat_contact"] = repeat
        await conn.execute("delete from conversation_topics where conversation_id=%s", (conversation_id,))  # summed up again
        return await fetch_one(conn, """
            insert into outcomes (tenant_id, conversation_id, customer_id, channel, type, intent, issue_key, issues,
              evidence, in_scope, is_test, ended_at, window_ends_at)
            values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            on conflict (conversation_id) do update set customer_id=excluded.customer_id, type=excluded.type,
              intent=excluded.intent, issue_key=excluded.issue_key, issues=excluded.issues, evidence=excluded.evidence, in_scope=excluded.in_scope,
              ended_at=excluded.ended_at, window_ends_at=excluded.window_ends_at
            returning *""",
            (tenant_id, conversation_id, conv["customer_id"], conv["channel"], typ, conv["intent"], conv["issue_key"],
             await _issues(conn, conversation_id), Jsonb(evidence), evidence["in_scope"],
             conv["is_test"], ended, ended + _window(cfg)))


async def finalize_due(tenant_id: uuid.UUID, now: dt.datetime | None = None) -> int:
    """Finalize every pending outcome whose re-contact window has closed."""
    now = now or dt.datetime.now(dt.UTC)
    n = 0
    async with tenant_tx(tenant_id) as conn:
        # Two workers must not each spend what is left of the cap, so finalizing takes turns per company.
        tenant = await fetch_one(conn, "select plan, settings from tenants where id=%s for no key update", (tenant_id,))
        terms, spent = billing.terms(tenant), await billing.spent(conn, now)
        due = await fetch_all(conn, "select * from outcomes where status='pending' and window_ends_at <= %s "
                                    "order by ended_at for update skip locked", (now,))
        for o in due:
            conv = await fetch_one(conn, "select * from conversations where id=%s", (o["conversation_id"],))
            repeat = await _repeat_contact(conn, o)
            if conv and conv["ended_at"] is None:
                if repeat is None:
                    continue  # open again for another reason; it is judged when it closes
                o["type"], o["evidence"] = await _classify(conn, conv)
            o["evidence"]["signals"] = await _signals(conn, o["conversation_id"])
            if repeat:
                o["evidence"]["repeat_contact"] = repeat
            why_not = _unverified(o, repeat)
            amount, uncharged = (Decimal(0), None) if why_not else _charge(terms, spent)
            spent += amount
            await conn.execute("""
                update outcomes set status='final', type=%s, verified=%s, billable=%s, amount_usd=%s, nonbillable_reason=%s,
    evidence=%s,
                  in_scope = in_scope or %s, finalized_at=%s where id=%s""",
                (o["type"], not why_not, amount > 0, amount, why_not or uncharged, Jsonb(o["evidence"]),
                 bool(o["evidence"].get("in_scope")), now, o["id"]))
            n += 1
    return n


def _unverified(o: dict, repeat: dict | None) -> str | None:
    if o["type"] != "resolved":
        return f"{o['type']} conversations are free"
    if o["is_test"]:
        return "test conversation"
    if repeat:
        return "repeat contact on the same issue inside the window"
    if any(s["kind"] == "negative" or (s["kind"] == "csat" and (s["value"] or 5) <= 2) for s in o["evidence"]["signals"]):
        return "negative customer signal"
    return None


def _charge(terms: billing.Terms, spent: Decimal) -> tuple[Decimal, str | None]:
    """What a verified resolution costs right now, and why when it is nothing."""
    if terms.rate is None:
        return Decimal(0), f"no rate has been agreed for the {terms.plan} plan"
    if terms.cap is not None and spent + terms.rate > terms.cap:
        return Decimal(0), "monthly spending cap reached"
    return terms.rate, None
