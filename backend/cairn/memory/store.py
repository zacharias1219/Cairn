"""Erasable memory (F7, section 10).

Memory holds structured facts and short conversation summaries, each
pointing back to its source conversation and customer. Live account data
is fetched when needed and never kept here. Memory is used only for the
workflows the tenant enabled and only with the customer's consent.

Erasure is complete by construction: ``ERASURE_REGISTRY`` lists every table
that can hold a customer's data, a CI test fails if a table with a
customer_id column is missing from it, and one job deletes across every
store and returns a receipt with counts per store. What other rows still say
about the person is found through the database catalog (``memory.scrub``).
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import uuid

from psycopg import AsyncConnection

from cairn.config import get_settings
from cairn.db.core import Jsonb, fetch_all, fetch_one, tenant_tx, vec
from cairn.db.locks import exclusive
from cairn.engine import skills
from cairn.engine.config import load_config
from cairn.engine.fence import untrusted
from cairn.knowledge.embed import embed
from cairn.llm.gateway import ModelCall, ModelGateway
from cairn.memory import erasure_log, scrub
from cairn.memory.erasure_log import BACKUP_RETENTION_DAYS
from cairn.security.pii import Tokenizer, without_pii

log = logging.getLogger("cairn.memory")
ERASURE_SLA_HOURS = 72

# table -> how the erasure job handles it. "delete": rows removed;
# "anonymize": the customer reference and content are stripped but counts and
# timestamps stay (billing must remain auditable); "log": the erasure log itself.
ERASURE_REGISTRY: dict[str, str] = {
    "customers": "delete",
    "conversations": "delete",
    "messages": "delete",
    "chat_sessions": "delete",
    "customer_signals": "delete",
    "turns": "delete",
    "checkpoints": "delete",
    "turn_traces": "delete",
    "supervisor_verdicts": "delete",
    "rule_decisions": "delete",
    "tool_calls": "delete",
    "handoffs": "delete",
    "outbox_emails": "delete",
    "memory_items": "delete",
    "conversation_topics": "delete",
    "pap_sessions": "delete",
    "pap_actions": "delete",
    "outcomes": "anonymize",
    "erasure_requests": "log",
}

# What an outcome keeps once its conversation is gone: the type, the money and the times.
STRIP_OUTCOME = """issue_key=null, issues='{}',
  evidence = jsonb_build_object('erased', true, 'turns', evidence->'turns',
    'tool_calls', coalesce(evidence->'tool_calls', to_jsonb(jsonb_array_length(coalesce(evidence->'tool_results','[]')))))"""

# In-process caches that may hold session data; erasure clears them too.
CACHE_HOOKS: list = []


async def remember(tenant_id: uuid.UUID, conversation_id: uuid.UUID) -> int:
    """Summarize a closed conversation into memory, if consent and config allow."""
    async with tenant_tx(tenant_id) as conn:
        conv = await fetch_one(conn, "select * from conversations where id=%s", (conversation_id,))
        if not conv or not conv["customer_id"] or conv["is_test"]:
            return 0
        cust = await fetch_one(conn, "select memory_consent, display_name, email, phone from customers where id=%s",
                               (conv["customer_id"],))
        cfg, _ = await load_config(conn)
        if not cust or not cust["memory_consent"] or not cfg.get("memory", {}).get("enabled", True):
            return 0
        if conv["intent"] not in set(cfg["memory"].get("workflows", [])):
            return 0
        msgs = await fetch_all(conn, "select role, content from messages where conversation_id=%s order by created_at",
                               (conversation_id,))
        calls = await fetch_all(conn, "select tool_name as tool, input as args, output, status from tool_calls "
                                      "where conversation_id=%s", (conversation_id,))
        outcome = await fetch_one(conn, "select type from outcomes where conversation_id=%s", (conversation_id,))
    facts = (conv["state"] or {}).get("facts", {})
    # The model sees tokens; the memory keeps what they stand for.
    tok = Tokenizer.from_state((conv["state"] or {}).get("tok"))
    for kind, value in (("NAME", cust["display_name"]), ("EMAIL", cust["email"]), ("PHONE", cust["phone"])):
        tok.know(kind, value)
    gw = ModelGateway(cfg.get("models"))
    res = await gw.run(ModelCall(
        step="summarize", system=skills.SUMMARY_SYSTEM,
        prompt=untrusted("transcript", tok.protect([dict(m) for m in msgs])),
        schema=skills.SUMMARY_SCHEMA,
        sandbox=lambda: skills.sandbox_summary(conv["intent"], facts, (outcome or {}).get("type", "open"),
                                               [dict(c) for c in calls]),
        max_tokens=1024))
    items = [("summary", tok.reveal(res.data["summary"]))] + [("fact", tok.reveal(f)) for f in res.data["facts"]]
    async with tenant_tx(tenant_id) as conn:
        # A conversation that was reopened is summed up again.
        await conn.execute("delete from memory_items where source_conversation_id=%s", (conversation_id,))
        for kind, content in items:
            await conn.execute("""
                insert into memory_items (tenant_id, customer_id, kind, content, embedding, source_conversation_id)
                values (%s,%s,%s,%s,%s::vector,%s)""",
                (tenant_id, conv["customer_id"], kind, content, vec(await embed(without_pii(content))), conversation_id))
    return len(items)


async def export_customer(tenant_id: uuid.UUID, customer_id: uuid.UUID) -> dict:
    async with tenant_tx(tenant_id) as conn:
        cust = await fetch_one(conn, "select * from customers where id=%s", (customer_id,))
        if cust is None:
            raise LookupError("customer not found")
        convs = await fetch_all(conn, "select id, channel, status, intent, started_at, ended_at from conversations "
                                      "where customer_id=%s order by started_at", (customer_id,))
        for c in convs:
            c["messages"] = await fetch_all(conn, "select role, content, created_at from messages "
                                                  "where conversation_id=%s order by created_at", (c["id"],))
        memory = await fetch_all(conn, "select kind, content, source_conversation_id, created_at from memory_items "
                                       "where customer_id=%s order by created_at", (customer_id,))
        actions = await fetch_all(conn, "select tool_name, input, output, status, created_at from tool_calls "
                                        "where customer_id=%s order by created_at", (customer_id,))
        signals = await fetch_all(conn, "select kind, value, comment, created_at from customer_signals "
                                        "where customer_id=%s", (customer_id,))
        pap = await fetch_all(conn, "select agent_identity, mode, scopes, consent, created_at, revoked_at "
                                    "from pap_sessions where customer_id=%s", (customer_id,))
    return {
        "exported_at": dt.datetime.now(dt.UTC).isoformat(),
        "customer": {k: cust[k] for k in ("id", "display_name", "email", "phone", "crm_id", "memory_consent",
                                          "created_at", "last_seen_at")},
        "conversations": convs, "memory": memory, "actions": actions, "signals": signals,
        "outside_agent_sessions": pap,
    }


async def erase_in_tx(conn: AsyncConnection, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> dict[str, int]:
    """Remove one customer from every store. Returns the counts for the receipt."""
    await conn.execute("select set_config('cairn.erasure', 'on', true)")
    cust = await fetch_one(conn, "select email, phone, crm_id from customers where id=%s for update", (customer_id,))
    columns = await scrub.text_columns(conn)
    pat = scrub.pattern(cust or {})
    ids = {"cust": customer_id, "pat": pat}
    # Their own conversations, and anonymous ones where they said who they were.
    ids["convs"] = [r["id"] for r in await fetch_all(conn, f"""
        select id from conversations c where customer_id=%(cust)s or (%(pat)s::text is not null and customer_id is null
          and (({scrub.mentions(columns, "conversations")}) or exists (select 1 from messages m
               where m.conversation_id = c.id and m.content ~* %(pat)s)))""", ids)]

    linked = {r["t"] for r in await fetch_all(conn, "select table_name as t from information_schema.columns "
                                                    "where table_schema='public' and column_name='conversation_id'")}
    where = {}
    for t, how in ERASURE_REGISTRY.items():
        if how == "delete" and t not in ("customers", "conversations"):
            where[t] = "customer_id=%(cust)s" + (" or conversation_id = any(%(convs)s)" if t in linked else "")
            if pat:  # a row nobody linked to them, such as the check that proved who they were
                where[t] += f" or (customer_id is null and ({scrub.mentions(columns, t)}))"
    where["conversations"] = "id = any(%(convs)s)"

    counts: dict[str, int] = {}
    for t, w in where.items():  # counted first: deleting one table empties others
        counts[t] = (await fetch_one(conn, f"select count(*) as n from {t} where {w}", ids))["n"]
    counts["memory_embeddings"] = counts["memory_items"]

    # Outcomes keep counts and timestamps but no content, so invoices stay auditable. One still waiting can no
    # longer be judged, because the signals that would speak against it are going too: it is never charged.
    cur = await conn.execute(f"""
        update outcomes set customer_id=null, {STRIP_OUTCOME},
          nonbillable_reason = case when status='pending' then 'the customer was erased before the window closed'
                                    else nonbillable_reason end,
          finalized_at = coalesce(finalized_at, now()), status='final'
        where customer_id = %(cust)s or conversation_id = any(%(convs)s)""", ids)
    counts["outcomes_anonymized"] = cur.rowcount

    for t, w in where.items():
        await conn.execute(f"delete from {t} where {w}", ids)
    cur = await conn.execute("delete from customers where id=%s", (customer_id,))
    counts["customers"] = cur.rowcount

    # What is left are mentions: other people's messages, saved test cases, jobs, the audit log.
    for old, new in ((re.escape(str(customer_id)), scrub.pseudonym(customer_id)), (pat, scrub.ERASED)):
        for t, n in (await scrub.replace_everywhere(conn, columns, old, new) if old else {}).items():
            counts[f"{t}_redacted"] = counts.get(f"{t}_redacted", 0) + n
    counts["session_cache"] = sum(int(hook(str(customer_id), ids["convs"]) or 0) for hook in CACHE_HOOKS)
    return counts


# ------------------------------------------------------------------ requests

_VIEW = """id, customer_id, requested_by, requested_at, completed_at, status, error, receipt,
  requested_at + make_interval(hours => %(sla)s) as due_at,
  coalesce(completed_at, now()) > requested_at + make_interval(hours => %(sla)s) as overdue"""


async def request_erasure(conn: AsyncConnection, tenant_id: uuid.UUID, customer_id: uuid.UUID, requested_by: str) -> dict:
    """The open request for this customer, or a new one. A repeated request keeps its original date."""
    row = await fetch_one(conn, "select id from erasure_requests where customer_id=%s and status <> 'completed' "
                                "order by requested_at limit 1 for update", (customer_id,))
    row = row or await fetch_one(conn, "insert into erasure_requests (tenant_id, customer_id, requested_by) "
                                       "values (%s,%s,%s) returning id", (tenant_id, customer_id, requested_by))
    return await erasure(conn, row["id"])


async def erasure(conn: AsyncConnection, request_id: uuid.UUID) -> dict | None:
    return await fetch_one(conn, f"select {_VIEW} from erasure_requests where id=%(id)s",
                           {"id": request_id, "sla": ERASURE_SLA_HOURS})


async def erasures(conn: AsyncConnection) -> dict:
    rows = await fetch_all(conn, f"select {_VIEW} from erasure_requests order by requested_at desc", {"sla": ERASURE_SLA_HOURS})
    done = [r for r in rows if r["status"] == "completed"]
    return {"items": rows, "sla": {
        "hours": ERASURE_SLA_HOURS, "completed": len(done), "open": len(rows) - len(done),
        "failed": sum(r["status"] == "failed" for r in rows), "overdue": sum(r["overdue"] for r in rows if r not in done),
        "within_sla_pct": round(100 * sum(not r["overdue"] for r in done) / len(done), 1) if done else None}}


async def erase_customer(tenant_id: uuid.UUID, customer_id: uuid.UUID | None, requested_by: str,
                         request_id: uuid.UUID | None = None) -> dict:
    """Erase now and return the receipt. A failure undoes everything but stays on the request."""
    async with tenant_tx(tenant_id) as conn:
        if request_id is None:
            request_id = (await request_erasure(conn, tenant_id, customer_id, requested_by))["id"]
        else:
            customer_id = (await fetch_one(conn, "select customer_id from erasure_requests where id=%s", (request_id,)))["customer_id"]
    async with exclusive(f"erase:{customer_id}"):
        async with tenant_tx(tenant_id) as conn:
            req = await fetch_one(conn, "update erasure_requests set status = case when status='completed' then status "
                                        "else 'running' end where id=%s returning *", (request_id,))
        if req["status"] == "completed":
            return req["receipt"]
        try:
            receipt = await _erase(tenant_id, customer_id, req)
        except Exception as e:
            async with tenant_tx(tenant_id) as conn:  # the kind of error only: its text may quote the data
                await conn.execute("update erasure_requests set status='failed', error=%s where id=%s",
                                   (type(e).__name__, request_id))
            raise
    try:
        await erasure_log.record(tenant_id)
    except OSError:
        log.exception("the erasure log could not be written; it is tried again every minute")
    return receipt


async def _erase(tenant_id: uuid.UUID, customer_id: uuid.UUID, req: dict) -> dict:
    async with tenant_tx(tenant_id) as conn:
        entry = {"request_id": str(req["id"]), "tenant_id": str(tenant_id), "customer_id": str(customer_id),
                 "identifiers": await scrub.hashes(conn, tenant_id, customer_id)}
        # Tickets we opened at the company's help desk are theirs to delete.
        tickets = await fetch_all(conn, "select external_ref from handoffs where customer_id=%s and external_ref is not null",
                                  (customer_id,))
        counts = await erase_in_tx(conn, tenant_id, customer_id)
        now = dt.datetime.now(dt.UTC)
        receipt = {
            "request_id": str(req["id"]), "customer_id": str(customer_id), "requested_at": req["requested_at"],
            "completed_at": now, "counts": counts, "help_desk_copies": [t["external_ref"] for t in tickets],
            "backup_retention_days": BACKUP_RETENTION_DAYS,
            "backups_expire_by": (now + dt.timedelta(days=BACKUP_RETENTION_DAYS)).date().isoformat(),
            "note": "Backups expire on a fixed window. " + (
                "After a restore, erasures are replayed from the external log before the system accepts traffic."
                if get_settings().erasure_log_path else
                "No external erasure log is configured, so after a restore this erasure must be repeated by hand."),
        }
        await conn.execute("update erasure_requests set status='completed', completed_at=%s, receipt=%s, error=null, "
                           "log_entry=%s where id=%s",
                           (now, Jsonb(receipt), Jsonb({**entry, "completed_at": now}), req["id"]))
        await conn.execute("""insert into admin_audit (tenant_id, actor_label, action, target, detail)
                              values (%s,%s,'privacy.erase',%s,%s)""",
                           (tenant_id, req["requested_by"], f"customer:{scrub.pseudonym(customer_id)}",
                            Jsonb({"request_id": req["id"], "counts": counts})))
    return receipt
