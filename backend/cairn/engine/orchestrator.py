"""The agent orchestrator (F2).

Each customer turn runs as a state machine of small steps:

    triage ─┬─> retrieve ─────────────> draft ─> supervise ─┬─> reply_rules ─> respond
            ├─> act (plan → tool) ─┬──> draft                ├─> draft (revise, at most twice)
            ├─> execute_pending ───┘                         ├─> blocked
            └─> escalate <───────────────────────────────────┘
                 (budgets, sensitive topics, supervisor timeouts, model outages)

State is checkpointed to Postgres after every step, together with that
step's trace record, so a killed process resumes at the last completed
step (``resume_turn``) and a turn can park while a human approves an
action and pick up where it left off (``continue_after_approval``).
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from psycopg import AsyncConnection

from cairn.channels import delivery
from cairn.channels.message import Attachment, Message
from cairn.db.core import Jsonb, fetch_all, fetch_one, tenant_tx, vec
from cairn.db.locks import exclusive
from cairn.engine import skills
from cairn.engine.config import load_config
from cairn.engine.fence import section, untrusted
from cairn.engine.visibility import visible_facts, visible_results, withheld
from cairn.jobs.queue import enqueue
from cairn.knowledge.embed import embed
from cairn.knowledge.store import search
from cairn.llm.gateway import ModelCall, ModelGateway, ModelResult, ModelUnavailable
from cairn.outcomes import issues
from cairn.outcomes.engine import on_customer_message
from cairn.rules.engine import Rule, evaluate, load_active_rules, record_decision
from cairn.security.pii import Tokenizer, find_pii, mask_obj, redact_cards, without_pii
from cairn.supervisor import detectors
from cairn.supervisor.supervisor import ActionInput, Review, ReviewInput, review, review_action
from cairn.tools import layer
from cairn.tools.layer import ToolSpec
from cairn.tools.transport import Transport, choose

Emit = Callable[[dict], Awaitable[None]]

STEP_LABELS = {
    "hold": "Passing your message to our team",
    "triage": "Understanding your request",
    "retrieve": "Checking our policies",
    "act": "Looking into your account",
    "execute_pending": "Taking care of it",
    "execute_approved": "Completing the approved request",
    "draft": "Writing a reply",
    "supervise": "Double-checking the reply",
    "reply_rules": "Applying business rules",
    "respond": "Sending",
    "escalate": "Connecting you with our team",
    "blocked": "Sending",
}

HOLD_MESSAGE = ("Thanks, I've added your message for our team. Someone has your conversation and will reply to you here.")
SAFE_DECLINE = ("I'm sorry, I can't help with that. I can help with orders, refunds, shipping and Trail Club "
                "membership. Is there something along those lines I can do for you?")
UNCONFIRMED_MESSAGE = ("I sent your request for {what}, but I haven't had confirmation back, so I can't tell you yet "
                       "whether it went through. I'm passing this to our team, who will check and get back to you "
                       "here. There's no need to ask again in the meantime.")
READ_ONLY_MESSAGE = ("This connection only has permission to look things up, so I can't make that change here. "
                     "Nothing has changed.")
TOOL_OFF_MESSAGE = ("Your request was approved, but I can't complete it from here right now, so nothing has changed "
                    "yet. I'm passing it to our team to finish, and they'll update you here.")
ESCALATION_MESSAGE = ("I'm bringing in a member of our team who can help with this. They'll see our whole "
                      "conversation, so you won't need to repeat anything.")


class SimulatedCrash(RuntimeError):
    """Raised by tests and the eval harness to kill a turn after a step."""


@dataclass
class TurnContext:
    tenant_id: uuid.UUID
    conversation_id: uuid.UUID
    turn_id: uuid.UUID
    config: dict
    config_version: int
    gateway: ModelGateway
    rules: list[Rule]
    tools: dict[str, ToolSpec]
    emit: Emit
    is_test: bool = False
    inject: dict = field(default_factory=dict)
    can_write: bool = True
    transport_override: Transport | None = None  # replay answers tool calls from a recording

    def tx(self):
        return tenant_tx(self.tenant_id)

    def transport(self, spec: ToolSpec) -> Transport:
        return self.transport_override or choose(spec, is_test=self.is_test)


@dataclass
class TurnResult:
    turn_id: str
    conversation_id: str
    status: str
    action: str
    reply: str
    verdict: str | None = None
    citations: list[dict] = field(default_factory=list)
    latency_ms: int = 0
    cost_usd: float = 0.0
    steps: int = 0
    approval: dict | None = None


async def _noop(_: dict) -> None:
    return None


# ----------------------------------------------------------------- entry

log = logging.getLogger("cairn.engine")
MAX_RESUMES = 3
MAX_QUERY = 1000


@asynccontextmanager
async def _turn_at_a_time(tenant_id: uuid.UUID, conversation_id: uuid.UUID | str, emit: Emit) -> AsyncIterator[None]:
    """Exclusive use of a conversation, in every process, with no earlier turn left half done."""
    async with exclusive(f"conversation:{conversation_id}"):
        async with tenant_tx(tenant_id) as conn:
            orphans = await fetch_all(conn, "select id from turns where conversation_id=%s and status='running' "
                                            "order by seq", (conversation_id,))
        for t in orphans:  # whoever was running these is gone, or we would not hold the lock
            await _resume(tenant_id, t["id"], emit, None)
        yield


async def _open_turn(conn: AsyncConnection, tenant_id, conv: dict, config_version: int | None,
                     approval_call_id=None) -> dict:
    return await fetch_one(conn, """
        insert into turns (tenant_id, conversation_id, customer_id, config_version, approval_call_id, seq)
        values (%s,%s,%s,%s,%s, (select coalesce(max(seq),0)+1 from turns where conversation_id=%s))
        returning id, seq""",
        (tenant_id, conv["id"], conv["customer_id"], config_version, approval_call_id, conv["id"]))


def _described(attachments: list[Attachment]) -> list[dict]:
    """What the agent hears about files: names and types only, and not endlessly many."""
    shown = [{"filename": a.filename[:120], "content_type": a.content_type[:80]} for a in attachments[:10]]
    return shown + [{"more": len(attachments) - 10}] * (len(attachments) > 10)


def _attached(state: dict, tok: Tokenizer) -> list[str]:
    files = state["message"].get("attachments")
    return [untrusted("attachments", tok.protect(files))] if files else []


def _without_cards(msg: Message) -> Message:
    """Nothing in Cairn needs a card number, so none gets past this point (section 11)."""
    envelope = dict(msg.channel.envelope)
    if envelope.get("subject"):
        envelope["subject"] = redact_cards(envelope["subject"])
    return msg.model_copy(update={
        "content": redact_cards(msg.content), "metadata": redact_cards(msg.metadata),
        "attachments": [a.model_copy(update={"filename": redact_cards(a.filename)}) for a in msg.attachments],
        "channel": msg.channel.model_copy(update={"envelope": envelope})})


async def handle_message(
    msg: Message, conversation_id: uuid.UUID, *, emit: Emit | None = None, config_override: dict | None = None,
    config_version: int | None = None, inject: dict | None = None, use_draft_config: bool = False,
) -> TurnResult:
    """Run one customer turn end to end."""
    tenant_id = uuid.UUID(msg.tenant_id)
    emit = emit or _noop
    msg = _without_cards(msg)
    async with _turn_at_a_time(tenant_id, conversation_id, emit):
        # The message, its turn and the first checkpoint are stored together: from here on it cannot be lost.
        async with tenant_tx(tenant_id) as conn:
            conv = await fetch_one(conn, "select * from conversations where id=%s for update", (conversation_id,))
            if conv is None:
                raise LookupError("conversation not found")
            await on_customer_message(conn, conv)
            cfg, version = (config_override, config_version or 0) if config_override else await load_config(
                conn, draft=use_draft_config)
            turn = await _open_turn(conn, tenant_id, conv, version)
            mrow = await fetch_one(conn, """
                insert into messages (tenant_id, conversation_id, customer_id, turn_id, role, channel, content,
                  attachments, metadata)
                values (%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                (tenant_id, conversation_id, conv["customer_id"], turn["id"],
                 "outside_agent" if msg.channel.type == "pap" else "customer", msg.channel.type, msg.content,
                 Jsonb([a.model_dump() for a in msg.attachments]), Jsonb({**msg.metadata, "channel": msg.channel.model_dump()})))
            await conn.execute("update turns set input_message_id=%s where id=%s", (mrow["id"], turn["id"]))
            await conn.execute("update conversations set last_activity_at=now() where id=%s", (conversation_id,))
            cstate = conv["state"] or {}
            state: dict[str, Any] = {
                "seq": turn["seq"], "steps": 0, "channel": msg.channel.type, "t0": time.time(),
                "cost_usd": float(cstate.get("cost_usd", 0.0)),
                "conversation_steps": int(cstate.get("conversation_steps", 0)),
                "message": {"id": str(mrow["id"]), "content": msg.content, "attachments": _described(msg.attachments)},
                "can_write": msg.can_write,
                "history": await _history(conn, conversation_id, exclude=mrow["id"]),
                "facts": cstate.get("facts", {}),
                "pending_action": cstate.get("pending_action"),
                "pending_approval": cstate.get("pending_approval"),
                "awaiting": cstate.get("awaiting"),
                "tok": cstate.get("tok", {}),
                "customer_id": str(conv["customer_id"]) if conv["customer_id"] else None,
                "untrusted_source": "outside_agent" if msg.channel.type == "pap" else "customer",
                "results": [], "attempts": 0, "verdicts": [], "act_iterations": 0,
                "hold_notice": bool(cstate.get("hold_notice")),
                # A person has this conversation: the message is kept for them and the AI says nothing more.
                "next": "hold" if conv["status"] == "escalated" else "triage",
            }
            if msg.customer.verified and msg.customer.email:
                state["facts"]["verified"] = True
                state["facts"]["email"] = msg.customer.email
            if conv["customer_id"]:
                known = await fetch_one(conn, "select display_name, email, phone from customers where id=%s",
                                        (conv["customer_id"],))
                tok = _tokenizer(state)
                for kind, value in (("NAME", known["display_name"]), ("EMAIL", known["email"]), ("PHONE", known["phone"])):
                    tok.know(kind, value)
            ctx = await _context(conn, tenant_id, conv, turn["id"], cfg, version, emit, inject)
            await _checkpoint(conn, ctx, state, "start", 0)
        return await _run(ctx, state)


async def resume_turn(tenant_id: uuid.UUID, turn_id: uuid.UUID | str, *, emit: Emit | None = None,
                      inject: dict | None = None, wait: float = 120.0) -> TurnResult:
    """Continue a turn from its last checkpoint (after a crash or restart).

    Raises Busy when another process still has the conversation after ``wait`` seconds."""
    async with tenant_tx(tenant_id) as conn:
        turn = await fetch_one(conn, "select conversation_id from turns where id=%s", (turn_id,))
    if turn is None:
        raise LookupError("turn not found")
    async with exclusive(f"conversation:{turn['conversation_id']}", wait=wait):
        return await _resume(tenant_id, turn_id, emit or _noop, inject)


async def _resume(tenant_id: uuid.UUID, turn_id: uuid.UUID | str, emit: Emit, inject: dict | None) -> TurnResult:
    async with tenant_tx(tenant_id) as conn:
        cp = await fetch_one(conn, "select * from checkpoints where turn_id=%s order by step_index desc limit 1",
                             (turn_id,))
        turn = await fetch_one(conn, "update turns set resumes=resumes+1 where id=%s returning *", (turn_id,))
        if cp is None or turn["resumes"] > MAX_RESUMES + 2:  # not even the handover works; stop trying
            log.error("turn %s could not be recovered", turn_id)
            await conn.execute("update turns set status='failed', completed_at=now() where id=%s", (turn_id,))
            return TurnResult(str(turn_id), str(turn["conversation_id"]), "failed", "none", "")
        conv = await fetch_one(conn, "select * from conversations where id=%s", (turn["conversation_id"],))
        cfg, version = await load_config(conn, version=turn["config_version"])
        ctx = await _context(conn, tenant_id, conv, turn["id"], cfg, version, emit, inject)
    state = cp["state"]
    if turn["status"] == "running" and turn["resumes"] > MAX_RESUMES:
        state["escalation"] = {"code": "interrupted", "reason": f"The turn stopped {MAX_RESUMES} times at step "
                                                                f"{state['next']}"}
        state["next"] = "escalate"
    elif conv["status"] == "escalated" and state.get("next") in ("triage", "retrieve", "act", "draft", "supervise") \
            and not state.get("action_result"):
        state["next"] = "hold"  # a person stepped in while this was stopped
    return await _run(ctx, state)


async def continue_after_approval(tenant_id: uuid.UUID, call_id: uuid.UUID | str, *, emit: Emit | None = None,
                                  ) -> TurnResult:
    """Resume a parked conversation once a human approved or denied its action."""
    emit = emit or _noop
    async with tenant_tx(tenant_id) as conn:
        call = await fetch_one(conn, "select * from tool_calls where id=%s", (call_id,))
    if call is None or call["status"] not in ("approved", "denied"):
        raise ValueError("call is not decided")
    async with _turn_at_a_time(tenant_id, call["conversation_id"], emit):
        async with tenant_tx(tenant_id) as conn:
            parked = await fetch_one(conn, "select * from checkpoints where turn_id=%s order by step_index desc limit 1",
                                     (call["turn_id"],))
            conv = await fetch_one(conn, "select * from conversations where id=%s for update", (call["conversation_id"],))
            prev = await fetch_one(conn, "select config_version from turns where id=%s", (call["turn_id"],))
            done = await fetch_one(conn, "select id from turns where approval_call_id=%s", (call_id,))
            if done:
                raise ValueError("this decision was already followed up")
            turn = await _open_turn(conn, tenant_id, conv, prev["config_version"], call_id)
            cfg, version = await load_config(conn, version=prev["config_version"])
            state = copy.deepcopy(parked["state"])
            state.update({
                "seq": turn["seq"], "steps": 0, "t0": time.time(), "history": await _history(conn, conv["id"]),
                "results": [], "attempts": 0, "verdicts": [], "act_iterations": 0, "draft": None, "feedback": None,
                # The conversation may have moved on while the action waited; keep what it knows now.
                **{k: v for k, v in (conv["state"] or {}).items()
                   if k in ("facts", "tok", "pending_action", "cost_usd", "conversation_steps")},
                "approval_call_id": str(call_id), "next": "execute_approved",
                "customer_id": str(conv["customer_id"]) if conv["customer_id"] else None, "final": None,
                "message": {"id": None, "content": ""},
            })
            ctx = await _context(conn, tenant_id, conv, turn["id"], cfg, version, emit, None)
            await _checkpoint(conn, ctx, state, "start", 0)
        return await _run(ctx, state)


async def _context(conn: AsyncConnection, tenant_id, conv: dict, turn_id, cfg, version, emit, inject) -> TurnContext:
    rules = await load_active_rules(conn)
    tools = await layer.load_tools(conn)
    if cfg.get("rules_override") is not None:
        rules = [Rule.from_row(r) for r in cfg["rules_override"]]
    return TurnContext(tenant_id, conv["id"], turn_id, cfg, version, ModelGateway(cfg.get("models")),
                       rules, tools, _never_raises(emit), conv["is_test"], inject or {})


def _never_raises(emit: Emit) -> Emit:
    """The live connection is a courtesy; losing it must not change what happens to the turn."""
    async def send(event: dict) -> None:
        try:
            await emit(event)
        except Exception:  # noqa: BLE001
            log.warning("live update not delivered", exc_info=True)
    return send


async def _history(conn: AsyncConnection, conversation_id, exclude=None, limit: int = 12) -> list[dict]:
    rows = await fetch_all(conn, """
        select role, content from messages where conversation_id=%s and (%s::uuid is null or id <> %s::uuid)
        order by created_at desc limit %s""", (conversation_id, exclude, exclude, limit))
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


# ------------------------------------------------------------- the loop

async def _run(ctx: TurnContext, state: dict) -> TurnResult:
    limits = ctx.config.get("limits", {})
    max_steps = int(limits.get("max_steps_per_turn", 16))
    max_total = int(limits.get("max_steps_per_conversation", 200))
    budget = float(limits.get("cost_budget_per_conversation_usd", 0.75))
    ctx.can_write = state.get("can_write", True)
    while state.get("next"):
        step = state["next"]
        if step not in ("hold", "escalate", "respond", "blocked"):
            if state["steps"] >= max_steps:
                state["escalation"] = {"code": "step_limit", "reason": f"step limit of {max_steps} reached"}
                step = "escalate"
            elif state.get("conversation_steps", 0) >= max_total:
                state["escalation"] = {"code": "step_limit",
                                       "reason": f"step limit of {max_total} for the conversation reached"}
                step = "escalate"
            elif state["cost_usd"] >= budget:
                state["escalation"] = {"code": "cost_budget", "reason": f"cost budget of ${budget:.2f} reached"}
                step = "escalate"
        await ctx.emit({"type": "status", "step": step, "label": STEP_LABELS.get(step, step)})
        t0 = time.perf_counter()
        trace: dict[str, Any] = {"kind": "step", "summary": "", "model": None, "input": {}, "output": {},
                                 "tokens": (0, 0), "cost": 0.0}
        try:
            nxt = await STEPS[step](ctx, state, trace)
        except ModelUnavailable as e:
            state["escalation"] = {"code": "model_unavailable", "reason": str(e)[:300]}
            trace.update(kind="error", summary="Every configured model failed; failing closed")
            nxt = "escalate"
        except Exception as e:  # noqa: BLE001 - fail closed: a person takes over, and the trail says why
            if step == "escalate":
                raise  # nothing safer is left; the turn stays 'running' and is picked up again
            log.exception("step %s failed in turn %s", step, ctx.turn_id)
            state["escalation"] = {"code": "internal_error", "reason": f"Step {step} failed: {type(e).__name__}"}
            trace.update(kind="error", summary=f"Step {step} failed; a person takes over",
                         output={"error": f"{type(e).__name__}: {e}"[:500]})
            nxt = "escalate"
        state["steps"] += 1
        state["conversation_steps"] = state.get("conversation_steps", 0) + 1
        state["next"] = nxt
        latency = int((time.perf_counter() - t0) * 1000)
        async with ctx.tx() as conn:
            await _checkpoint(conn, ctx, state, step, state["steps"], trace=trace, latency=latency)
        if ctx.inject.get("crash_after") == step:
            raise SimulatedCrash(f"simulated crash after {step}")
    return _result_from_state(ctx.turn_id, ctx.conversation_id, state)


def _result_from_state(turn_id, conversation_id, state: dict) -> TurnResult:
    final = state.get("final") or {}
    return TurnResult(
        turn_id=str(turn_id), conversation_id=str(conversation_id), status=final.get("status", "completed"),
        action=final.get("action", "reply"), reply=final.get("text", ""), verdict=final.get("verdict"),
        citations=final.get("citations", []), latency_ms=final.get("latency_ms", 0),
        cost_usd=round(state.get("turn_cost", 0.0), 6), steps=state.get("steps", 0),
        approval=state.get("pending_approval"),
    )


async def _checkpoint(conn: AsyncConnection, ctx: TurnContext, state: dict, step: str, index: int, *,
                      trace: dict | None = None, latency: int = 0) -> None:
    await conn.execute("""
        insert into checkpoints (tenant_id, conversation_id, customer_id, turn_id, step_index, step, next_step, state)
        values (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (ctx.tenant_id, ctx.conversation_id, state.get("customer_id"), ctx.turn_id, index, step,
         state.get("next"), Jsonb(state)))
    if trace is not None:
        tin, tout = trace["tokens"]
        known = Tokenizer.from_state(state["tok"])
        await conn.execute("""
            insert into turn_traces (tenant_id, conversation_id, customer_id, turn_id, seq, step, kind, summary,
              model, input, output, latency_ms, input_tokens, output_tokens, cost_usd)
            values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (ctx.tenant_id, ctx.conversation_id, state.get("customer_id"), ctx.turn_id, index, step,
             trace["kind"], trace["summary"], trace["model"], Jsonb(mask_obj(trace["input"], known)),
             Jsonb(mask_obj(trace["output"], known)), latency, tin, tout, trace["cost"]))
        await conn.execute("update turns set steps=%s, cost_usd=cost_usd+%s where id=%s",
                           (index, trace["cost"], ctx.turn_id))


def _account(state: dict, trace: dict, res: ModelResult) -> None:
    state["cost_usd"] = state.get("cost_usd", 0.0) + res.cost_usd
    state["turn_cost"] = state.get("turn_cost", 0.0) + res.cost_usd
    tin, tout = trace["tokens"]
    trace["tokens"] = (tin + res.input_tokens, tout + res.output_tokens)
    trace["cost"] = round(trace["cost"] + res.cost_usd, 6)
    trace["model"] = res.model + (" (fallback)" if res.fallback_used else "")


def _tokenizer(state: dict) -> Tokenizer:
    """The conversation's tokens. New ones land in ``state``, so a value keeps its token from turn to turn."""
    tok = Tokenizer.from_state(state["tok"])
    facts = visible_facts(state["facts"])
    order = facts.get("order") or {}
    for kind, value in (("EMAIL", facts.get("email")), ("ADDRESS", facts.get("address")),
                        ("EMAIL", order.get("customer_email")), ("ADDRESS", order.get("shipping_address"))):
        tok.know(kind, value)
    state["tok"] = tok.to_state()
    return tok


def _brand(ctx: TurnContext) -> str:
    return ctx.config.get("brand", {}).get("name", "Acme Outfitters")


# ------------------------------------------------------------------ steps

async def step_triage(ctx: TurnContext, state: dict, trace: dict) -> str:
    tok = _tokenizer(state)
    text = state["message"]["content"]
    safe_text = tok.protect(text)
    policy = ctx.config.get("policy", {})

    async def screen() -> dict:
        # Input screening runs in parallel with triage (supervisor, F3).
        return {"injection": detectors.detect_injection(text),
                "sensitive": detectors.detect_sensitive(text, policy.get("sensitive_topics", []))}

    pending = state.get("pending_action")
    awaiting = state.get("awaiting")
    call = ModelCall(
        step="triage", system=skills.TRIAGE_SYSTEM.format(brand=_brand(ctx)),
        prompt="\n".join([
            section("pending_action", tok.protect(pending)), section("awaiting_answer_for", awaiting),
            untrusted("history", tok.protect(state["history"][-6:])),
            untrusted(f"{state['untrusted_source']}_message", safe_text), *_attached(state, tok)]),
        schema=skills.TRIAGE_SCHEMA,
        sandbox=lambda: skills.sandbox_triage(safe_text, pending_action=pending, awaiting=awaiting),
        max_tokens=1024,
    )
    res, scr = await asyncio.gather(ctx.gateway.run(call), screen())
    _account(state, trace, res)
    tri = res.data
    state["intent"] = tri["intent"]
    state["triage"] = tri
    state["injection"] = scr["injection"]
    state["sensitive"] = scr["sensitive"]
    facts = state["facts"]
    for k in ("order_id", "amount", "address"):
        if tri.get(k):
            facts[k] = tok.reveal(tri[k])
    if tri.get("email") and not (facts.get("verified") and facts.get("email")):
        facts["email"] = tok.reveal(tri["email"])
    trace.update(kind="model", summary=f"Intent {tri['intent']} ({tri['confidence']:.0%})"
                 + (f" · injection signals: {len(scr['injection'])}" if scr["injection"] else ""),
                 input={"message": text, "pending_action": pending},
                 output={**tri, "injection": scr["injection"], "sensitive": scr["sensitive"]})

    intent = tri["intent"]
    if pending and intent not in ("confirm_yes", "confirm_no"):
        state["pending_action"] = None
    if any(s["action"] == "escalate" for s in scr["sensitive"]):
        state["escalation"] = {"code": "sensitive_topic",
                               "reason": "Sensitive topic: " + ", ".join(s["topic"] for s in scr["sensitive"])}
        return "escalate"
    if intent == "human_request":
        state["escalation"] = {"code": "customer_request", "reason": "Customer asked for a person"}
        return "escalate"
    if intent == "confirm_yes" and pending:
        return "execute_pending"
    if intent == "confirm_no" and pending:
        state["pending_action"] = None
        state["draft_kind"] = "declined_confirmation"
        return "draft"
    if intent in skills.ACT_INTENTS:
        return "act"
    return "retrieve"


async def step_retrieve(ctx: TurnContext, state: dict, trace: dict) -> str:
    q = f"{state['triage'].get('search_query', '')} {state['message']['content']}".strip()
    q = without_pii(q[:MAX_QUERY])  # personal data is never a search term
    async with ctx.tx() as conn:
        hits = await search(conn, q, k=int(ctx.config.get("retrieval", {}).get("top_k", 3)))
        memory = await _recall(ctx, conn, state, q)
    if state.get("intent") == "out_of_scope" and not state.get("injection") and hits and hits[0].coverage >= 0.6:
        # Knowledge-aware triage: the tenant's own sources answer it, so it is in scope.
        state["intent"] = "policy_question"
    elif state.get("intent") == "out_of_scope":
        hits = []
    state["sources"] = [h.as_dict() for h in hits]
    state["memory"] = memory
    state.setdefault("draft_kind", "answer")
    trace.update(kind="retrieval", summary=f"{len(hits)} source chunk(s), {len(memory)} memory item(s)",
                 input={"query": q},
                 output={"sources": [{"chunk_id": h.chunk_id, "title": h.title, "heading": h.heading,
                                      "score": h.score, "stale": h.stale, "content": h.content[:400]} for h in hits],
                         "memory": memory})
    return "draft"


async def _recall(ctx: TurnContext, conn: AsyncConnection, state: dict, q: str) -> list[str]:
    mem_cfg = ctx.config.get("memory", {})
    cid = state.get("customer_id")
    if not cid or not mem_cfg.get("enabled", True):
        return []
    if state.get("intent") not in mem_cfg.get("workflows", []):
        return []
    cust = await fetch_one(conn, "select memory_consent, email from customers where id=%s", (cid,))
    if not cust or not cust["memory_consent"]:
        return []
    facts = state["facts"]
    if not facts.get("verified") or not cust["email"] or (facts.get("email") or "").lower() != cust["email"]:
        return []  # only for the customer themselves: a From address can be anyone's
    rows = await fetch_all(conn, """
        select content from memory_items where customer_id=%s and (source_conversation_id is distinct from %s)
        order by embedding <=> %s::vector limit 3""", (cid, ctx.conversation_id, vec(await embed(q))))
    return [r["content"] for r in rows]


def _ids(ctx: TurnContext, state: dict) -> dict:
    return {"conversation_id": ctx.conversation_id, "customer_id": state.get("customer_id"), "turn_id": ctx.turn_id}


def _rule_context(ctx: TurnContext, state: dict) -> dict:
    f = state["facts"]
    return {
        "customer": {"verified": bool(f.get("verified")), "email": f.get("email")},
        "order": f.get("order") or {},
        "subscription": f.get("subscription") or {},
        "conversation": {"channel": state["channel"], "turn": state["seq"],
                         "outside_agent": state["untrusted_source"] == "outside_agent"},
        "intent": state.get("intent"),
    }


def _absorb(state: dict, tool: str, args: dict, out: dict | None, status: str) -> None:
    f = state["facts"]
    if status != "succeeded" or out is None:
        return
    if tool == "lookup_order":
        f["order"] = out
        f["order_id"] = out.get("order_id")
    elif tool == "verify_customer":
        if out.get("verified"):
            f["verified"] = True
            f["email"] = args["email"]
            f.pop("verify_failed", None)
        else:
            f["verify_failed"] = True
    elif tool == "lookup_subscription":
        f["subscription"] = out
        f["subscription_email"] = args["email"]  # whose it is: not always the person asking


async def _link_customer(ctx: TurnContext, state: dict) -> None:
    """Identity resolution: attach a verified email to a customer record."""
    email = state["facts"].get("email")
    if not (state["facts"].get("verified") and email) or state.get("customer_id"):
        return
    async with ctx.tx() as conn:
        row = await fetch_one(conn, """
            insert into customers (tenant_id, email) values (%s, lower(%s))
            on conflict (tenant_id, email) do update set last_seen_at = now() returning id""", (ctx.tenant_id, email))
        cid = row["id"]
        await conn.execute("update conversations set customer_id=%s where id=%s", (cid, ctx.conversation_id))
        for table in ("messages", "turns", "checkpoints", "chat_sessions", "tool_calls"):
            await conn.execute(f"update {table} set customer_id=%s where conversation_id=%s and customer_id is null",
                               (cid, ctx.conversation_id))
    state["customer_id"] = str(cid)


async def step_act(ctx: TurnContext, state: dict, trace: dict) -> str:
    state["act_iterations"] += 1
    if state["act_iterations"] > 6:
        state["escalation"] = {"code": "plan_loop", "reason": "Too many planning iterations"}
        return "escalate"
    tok = _tokenizer(state)
    facts = state["facts"]
    tools = [t.prompt_view() for t in ctx.tools.values() if ctx.can_write or not t.is_write]
    call = ModelCall(
        step="plan", system=skills.PLAN_SYSTEM.format(brand=_brand(ctx)),
        prompt="\n".join([
            section("intent", state["intent"]), section("tools", tools),
            untrusted("facts", tok.protect(visible_facts(facts))),
            untrusted("tool_results", tok.protect(visible_results(facts, state["results"]))),
            untrusted(f"{state['untrusted_source']}_message", tok.protect(state["message"]["content"])),
            *_attached(state, tok), "Choose the next action."]),
        schema=skills.PLAN_SCHEMA, sandbox=lambda: skills.sandbox_plan(state["intent"], facts, state["results"]),
        max_tokens=2048,
    )
    res = await ctx.gateway.run(call)
    _account(state, trace, res)
    plan = res.data
    trace.update(kind="plan", summary=f"Plan: {plan['action']}" + (f" {plan['tool']}" if plan.get("tool") else ""),
                 input={"intent": state["intent"], "facts": facts}, output=plan)

    if plan["action"] == "ask":
        state["draft_kind"] = "ask"
        state["question"] = tok.reveal(plan.get("question") or "Could you tell me a bit more?")
        return "draft"
    if plan["action"] == "escalate":
        state["escalation"] = {"code": "planner", "reason": plan.get("reason", "Planner escalated")}
        return "escalate"
    if plan["action"] == "respond":
        state["draft_kind"] = "answer"
        return "retrieve" if not state.get("sources") and state["intent"] != "order_status" else "draft"

    spec = ctx.tools.get(plan.get("tool") or "")
    try:
        args = tok.reveal(json.loads(plan.get("arguments_json") or "{}"))
    except json.JSONDecodeError:
        args = None
    if spec is None or not isinstance(args, dict):
        state["results"].append({"tool": plan.get("tool"), "args": args, "status": "refused",
                                 "error": "unknown tool or malformed arguments"})
        trace["summary"] += " · refused (unknown tool or malformed arguments)"
        return "act"

    if spec.is_write:
        # Check rules before asking: never ask a customer to confirm something policy forbids.
        out = await _call_tool(ctx, state, spec, args, scope="proposal", propose=True)
        trace["output"] = {**plan, "rules": out.decision.as_dict() if out.decision else None, "error": out.error}
        if out.status == "proposed" and not ctx.config.get("confirm_writes", True):
            return await _act_unasked(ctx, state, trace, spec, args, out)
        if out.status == "proposed":
            state["facts"].update(out.record)
            # The id names this one confirmation: saying yes to it twice acts once, a new request acts again.
            state["pending_action"] = {"tool": spec.name, "args": args, "confirmation_id": uuid.uuid4().hex,
                                       "requires_approval": out.reason == "approval"}
            state["draft_kind"] = "confirm"
            trace["summary"] += " · awaiting customer confirmation"
            return "draft"
        state["results"].append(_result(spec.name, args, out))
        if out.reason == "schema_invalid":
            trace["summary"] += " · refused (arguments do not match the tool)"
            return "act"
        state["action_result"] = state["results"][-1]
        state["draft_kind"] = "action_result"
        trace["summary"] += {"rule_block": " · blocked by rule", "read_only": " · refused (read only)"}.get(
            out.reason or "", " · record unavailable")
        return "draft"

    out = await _call_tool(ctx, state, spec, args, scope=str(ctx.turn_id))
    state["results"].append(_result(spec.name, args, out))
    trace["output"] = {**plan, "tool_status": out.status, "tool_output": out.output, "error": out.error}
    trace["summary"] += f" → {out.status}"
    if out.status == "unknown":
        return _unconfirmed(state, spec.name, args)
    _absorb(state, spec.name, args, out.output, out.status)
    await _link_customer(ctx, state)
    return "act"


async def _act_unasked(ctx: TurnContext, state: dict, trace: dict, spec: ToolSpec, args: dict,
                       proposal: layer.ToolOutcome) -> str:
    """With confirmations switched off, the supervisor stands in for the customer's "yes"."""
    facts = state["facts"]
    rv = await review_action(ActionInput(
        tool=spec.name, description=spec.description, args=args, intent=state["intent"],
        customer_message=state["message"]["content"], history=state["history"],
        records={"order": facts.get("order"), "subscription": facts.get("subscription")},
        injection=state.get("injection", []), tokenizer=_tokenizer(state)),
        ctx.gateway, timeout_ms=int(ctx.config.get("supervisor", {}).get("timeout_ms", 3500)),
        force_timeout=bool(ctx.inject.get("supervisor_timeout")))
    await _record_verdict(ctx, state, trace, rv, attempt=0)
    trace["output"]["review"] = rv.as_dict()
    if rv.verdict != "approve":
        trace["summary"] += f" · not approved by the supervisor ({rv.reason_code})"
        state["escalation"] = {"code": rv.reason_code, "reason": f"{spec.name} was not run: " + "; ".join(rv.reasons)}
        return "escalate"
    facts.update(proposal.record)
    out = await _call_tool(ctx, state, spec, args, scope=str(ctx.turn_id))
    state["results"].append(_result(spec.name, args, out))
    trace["output"].update(tool_status=out.status, tool_output=out.output, error=out.error)
    trace["summary"] += f" → {out.status}"
    if out.status == "unknown":
        return _unconfirmed(state, spec.name, args)
    _absorb(state, spec.name, args, out.output, out.status)
    return _report_action(state, out)


async def _record_verdict(ctx: TurnContext, state: dict, trace: dict, rv: Review, *, attempt: int) -> None:
    if rv.model_result:
        _account(state, trace, rv.model_result)
    trace["model"] = rv.model
    async with ctx.tx() as conn:
        await conn.execute("""
            insert into supervisor_verdicts (tenant_id, conversation_id, customer_id, turn_id, attempt, verdict,
              reason_code, reasons, checks, model, latency_ms)
            values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (ctx.tenant_id, ctx.conversation_id, state.get("customer_id"), ctx.turn_id, attempt, rv.verdict,
             rv.reason_code, Jsonb(rv.reasons), Jsonb(rv.checks), rv.model, rv.latency_ms))


async def _call_tool(ctx: TurnContext, state: dict, spec: ToolSpec, args: dict, *, scope: str,
                     propose: bool = False) -> layer.ToolOutcome:
    if spec.is_write and not ctx.can_write:
        return layer.ToolOutcome("refused", error="this session may only read", reason="read_only",
                                 customer_message=READ_ONLY_MESSAGE)
    return await layer.request_tool(None, ctx.tenant_id, spec, args, rules=ctx.rules,
                                    rule_context=_rule_context(ctx, state), ids=_ids(ctx, state), scope=scope,
                                    source=state["untrusted_source"], transport_for=ctx.transport, propose=propose)


def _result(tool: str, args: dict, out: layer.ToolOutcome) -> dict:
    return {"tool": tool, "args": args, "status": out.status, "call_id": out.call_id, "output": out.output,
            "error": out.error, "customer_message": out.customer_message, "reason": out.reason}


def _report_action(state: dict, out: layer.ToolOutcome) -> str:
    """Tell the customer how the latest action in ``results`` went."""
    r = state["action_result"] = state["results"][-1]
    if out.status == "pending_approval":
        state["pending_approval"] = {"call_id": out.call_id, "tool": r["tool"], "args": r["args"], "reason": out.reason}
    state["draft_kind"] = "action_result"
    return "draft"


def _unconfirmed(state: dict, tool: str, args: dict) -> str:
    """The action may or may not have happened. Say exactly that, and let a person find out."""
    what = {"issue_refund": f"a refund of ${float(args.get('amount') or 0):,.2f}",
            "cancel_subscription": "the cancellation of your membership",
            "update_shipping_address": "the address change"}.get(tool, tool.replace("_", " "))
    if args.get("order_id"):
        what += f" on order {args['order_id']}"
    state["escalation"] = {"code": "action_unconfirmed",
                           "reason": f"{tool} was sent but its result is unknown. Check whether it happened before "
                                     "doing it again."}
    state["escalation_text"] = UNCONFIRMED_MESSAGE.format(what=what)
    return "escalate"


async def step_execute_pending(ctx: TurnContext, state: dict, trace: dict) -> str:
    p = state.get("pending_action")
    spec = ctx.tools.get(p["tool"]) if p else None
    if spec is None:
        state["pending_action"] = None
        state["draft_kind"] = "answer"
        return "draft"
    out = await _call_tool(ctx, state, spec, p["args"], scope=p["confirmation_id"])
    state["pending_action"] = None
    state["results"].append(_result(spec.name, p["args"], out))
    trace.update(kind="tool", summary=f"{spec.name} → {out.status}" + (" (deduplicated)" if out.deduplicated else ""),
                 input={"tool": spec.name, "args": p["args"], "risk_tier": spec.risk_tier},
                 output={"status": out.status, "output": out.output, "error": out.error,
                         "rules": out.decision.as_dict() if out.decision else None, "reason": out.reason})
    if out.status == "unknown":
        return _unconfirmed(state, spec.name, p["args"])
    _absorb(state, spec.name, p["args"], out.output, out.status)
    return _report_action(state, out)


async def step_execute_approved(ctx: TurnContext, state: dict, trace: dict) -> str:
    call_id = state["approval_call_id"]
    async with ctx.tx() as conn:
        call = await fetch_one(conn, "select * from tool_calls where id=%s", (call_id,))
    tool, args = call["tool_name"], call["input"]
    if call["status"] == "denied":
        out = layer.ToolOutcome("denied", call_id, reason="denied")
    else:
        out = await layer.execute_approved(ctx.tenant_id, call_id, rules=ctx.rules,
                                           rule_context=_rule_context(ctx, state), ids=_ids(ctx, state),
                                           transport_for=ctx.transport)
    state["pending_approval"] = None
    result = {**_result(tool, args, out), "note": call["decision_note"] or "", "approver": call["approver_label"]}
    state["results"].append(result)
    trace.update(kind="tool", summary=f"{tool} {out.status} after review by {call['approver_label']}",
                 input={"call_id": call_id, "decision": "denied" if out.status == "denied" else "approved",
                        "approver": call["approver_label"]},
                 output=result)
    if out.status == "unknown":
        return _unconfirmed(state, tool, args)
    if out.reason == "tool_unavailable":
        state["escalation"] = {"code": "tool_unavailable",
                               "reason": f"{tool} was approved by {call['approver_label']}, but the tool is switched "
                                         "off, so nothing was done."}
        state["escalation_text"] = TOOL_OFF_MESSAGE
        return "escalate"
    _absorb(state, tool, args, out.output, out.status)
    return _report_action(state, out)


def _draft_ctx(ctx: TurnContext, state: dict) -> dict:
    return {
        "brand": _brand(ctx), "intent": state.get("intent") or "", "kind": state.get("draft_kind", "answer"),
        "customer_message": state["message"]["content"], "history": state["history"],
        "sources": state.get("sources") or [],
        "tool_results": visible_results(state["facts"], state.get("results") or []),
        "facts": visible_facts(state["facts"]),
        "pending_action": state.get("pending_action") if state.get("draft_kind") == "confirm" else None,
        "action_result": state.get("action_result") if state.get("draft_kind") == "action_result" else None,
        "question": state.get("question") if state.get("draft_kind") == "ask" else None,
        "memory": state.get("memory") or [], "feedback": state.get("feedback"),
        "attachments": state["message"].get("attachments"),
    }


async def step_draft(ctx: TurnContext, state: dict, trace: dict) -> str:
    dctx = _draft_ctx(ctx, state)
    attempt = state["attempts"]
    seeded = (ctx.inject.get("drafts") or [])
    tok = _tokenizer(state)
    if attempt < len(seeded) and seeded[attempt] is not None:
        draft = {"reply": seeded[attempt], "citations": []}
        trace.update(kind="model", model="seeded failure (eval harness)",
                     summary=f"Draft attempt {attempt + 1} (seeded failure)")
    else:
        voice = ctx.config.get("tone", {}).get("voice", "Warm, concise and plain-spoken.")
        res = await ctx.gateway.run(ModelCall(
            step="draft", system=skills.DRAFT_SYSTEM.format(brand=_brand(ctx), voice=voice),
            prompt=skills.draft_prompt(tok.protect(dctx)), schema=skills.DRAFT_SCHEMA,
            sandbox=lambda: skills.sandbox_draft(dctx), max_tokens=2048))
        _account(state, trace, res)
        draft = {"reply": tok.reveal(res.data["reply"]).strip(), "citations": tok.reveal(res.data["citations"])}
        trace.update(kind="model", summary=f"Draft attempt {attempt + 1} ({dctx['kind']})")
    state["draft"] = draft
    state["attempts"] = attempt + 1
    trace["input"] = {"kind": dctx["kind"], "feedback": dctx["feedback"],
                      "sources": [s["chunk_id"] for s in dctx["sources"]]}
    trace["output"] = draft
    return "supervise"


def _allowed_pii(state: dict) -> set[str]:
    """Personal data this person may read: their own, what they typed, and what the business publishes."""
    facts = visible_facts(state["facts"])
    order = facts.get("order") or {}
    own = [facts.get("email") if facts.get("verified") else None, facts.get("address"),
           order.get("customer_email"), order.get("shipping_address")]
    said = [state["message"]["content"], *(h["content"] for h in state["history"] if h["role"] == "customer")]
    published = [s["content"] for s in state.get("sources") or []]
    return {v.lower() for v in own if v} | {v.lower() for text in said + published for _, v in find_pii(text)}


async def step_supervise(ctx: TurnContext, state: dict, trace: dict) -> str:
    sup_cfg = ctx.config.get("supervisor", {})
    draft = state["draft"]
    tok = _tokenizer(state)
    facts = visible_facts(state["facts"])
    results_for_review = []
    for r in visible_results(state["facts"], state.get("results", [])):
        rr = dict(r)
        if r.get("customer_message"):
            rr["output"] = {**(r.get("output") or {}), "rule_message": r["customer_message"]}
        results_for_review.append(rr)
    if state.get("pending_action") and state.get("draft_kind") == "confirm":
        results_for_review.append({"tool": state["pending_action"]["tool"], "args": state["pending_action"]["args"],
                                   "status": "proposed", "output": {
                                       "subscription": facts.get("subscription"), "order": facts.get("order")}})
    inp = ReviewInput(
        draft=draft["reply"], citations=draft.get("citations", []), intent=state.get("intent") or "",
        route=state.get("draft_kind", "answer"), customer_message=state["message"]["content"],
        history=state["history"], sources=state.get("sources") or [], tool_results=results_for_review,
        memory=state.get("memory") or [],
        succeeded_tools={r["tool"] for r in state.get("results", []) if r.get("status") == "succeeded"},
        allowed_pii=_allowed_pii(state),
        private_texts=[skills.DRAFT_SYSTEM, skills.PLAN_SYSTEM, skills.TRIAGE_SYSTEM]
        + [json.dumps(ctx.config.get("internal_notes", ""))],
        policy=ctx.config.get("policy", {}) | {"tone": ctx.config.get("tone", {}),
                                               "brand": _brand(ctx)},
        injection=state.get("injection", []), withheld=withheld(state), tokenizer=tok,
        attachments=state["message"].get("attachments") or [],
    )
    rv = await review(inp, ctx.gateway, timeout_ms=int(sup_cfg.get("timeout_ms", 3500)),
                      force_timeout=bool(ctx.inject.get("supervisor_timeout")))
    await _record_verdict(ctx, state, trace, rv, attempt=state["attempts"])
    state["verdicts"].append({"attempt": state["attempts"], "verdict": rv.verdict, "reason_code": rv.reason_code,
                              "reasons": rv.reasons})
    state["review"] = rv.as_dict()
    trace.update(kind="supervisor", summary=f"Verdict {rv.verdict} · {rv.reason_code}",
                 input={"draft": draft["reply"], "citations": draft.get("citations", [])}, output=rv.as_dict())

    if rv.verdict == "approve":
        return "reply_rules"
    if rv.verdict == "revise":
        if state["attempts"] > int(sup_cfg.get("max_revisions", 2)):
            state["escalation"] = {"code": "revision_limit",
                                   "reason": f"Draft rejected {state['attempts']} times: {rv.reason_code}"}
            return "escalate"
        state["feedback"] = tok.reveal(rv.feedback) or "Fix the issues the supervisor found."
        return "draft"
    if rv.verdict == "block":
        state["block"] = {"reason_code": rv.reason_code, "reasons": rv.reasons}
        if state.get("intent") in skills.ACT_INTENTS:
            state["escalation"] = {"code": f"blocked_{rv.reason_code}", "reason": "; ".join(rv.reasons)}
            return "escalate"
        return "blocked"
    state["escalation"] = {"code": rv.reason_code, "reason": "; ".join(rv.reasons)}
    return "escalate"


async def step_reply_rules(ctx: TurnContext, state: dict, trace: dict) -> str:
    reply = state["draft"]["reply"]
    rctx = {**_rule_context(ctx, state), "reply": reply}
    decision = evaluate(ctx.rules, "reply", rctx)
    async with ctx.tx() as conn:
        await record_decision(conn, ctx.tenant_id, _ids(ctx, state), decision, "reply", None, rctx)
    trace.update(kind="rules", summary=f"Reply rules: {decision.outcome} ({len(decision.evaluated)} evaluated)",
                 input={"reply": reply}, output=decision.as_dict())
    if decision.outcome == "block":
        state["block"] = {"reason_code": "reply_rule", "reasons": [f.message for f in decision.firings]}
        return "blocked"
    if decision.outcome == "require_approval":
        state["escalation"] = {"code": "reply_rule_approval",
                               "reason": "; ".join(f.message or f.name for f in decision.firings)}
        return "escalate"
    return "respond"


async def _finish(ctx: TurnContext, state: dict, *, text: str, action: str, verdict: str | None,
                  status: str, conv_status: str, citations: list[dict] | None = None,
                  extra_meta: dict | None = None, handoff: dict | None = None) -> None:
    """Store the reply, close the turn and queue delivery in one transaction. Does nothing the second time."""
    latency = int((time.time() - state["t0"]) * 1000)
    citations = citations or []
    async with ctx.tx() as conn:
        turn = await fetch_one(conn, "select status, reply_message_id from turns where id=%s for update", (ctx.turn_id,))
        if turn["status"] != "running":  # a process died right after sending; the customer has this reply
            sent = await fetch_one(conn, "select content, metadata from messages where id=%s", (turn["reply_message_id"],))
            meta = sent["metadata"] if sent else {}
            state["final"] = {"text": sent["content"] if sent else "", "action": meta.get("action", action),
                              "verdict": meta.get("verdict"), "status": turn["status"],
                              "citations": meta.get("citations", []), "latency_ms": latency,
                              "message_id": str(turn["reply_message_id"])}
            return
        if handoff:
            await _hand_off(conn, ctx, handoff)
        conv = await fetch_one(conn, "select customer_id from conversations where id=%s", (ctx.conversation_id,))
        cid = conv["customer_id"]
        message_id = None
        if text:
            m = await fetch_one(conn, """
                insert into messages (tenant_id, conversation_id, customer_id, turn_id, role, channel, content, metadata)
                values (%s,%s,%s,%s,'agent',%s,%s,%s) returning id""",
                (ctx.tenant_id, ctx.conversation_id, cid, ctx.turn_id, state["channel"], text,
                 Jsonb({"citations": citations, "verdict": verdict, "action": action, **(extra_meta or {})})))
            message_id = str(m["id"])
        await conn.execute("""
            update turns set status=%s, reply_message_id=%s, final_action=%s, final_verdict=%s, latency_ms=%s,
              intent=%s, issues=%s, completed_at=now() where id=%s""",
            (status, message_id, action, verdict, latency, state.get("intent"), issues.of_turn(state), ctx.turn_id))
        cstate = {"facts": state["facts"], "pending_action": state.get("pending_action"),
                  "pending_approval": state.get("pending_approval"), "tok": state["tok"],
                  "cost_usd": state["cost_usd"], "conversation_steps": state.get("conversation_steps", 0),
                  "last_intent": state.get("intent"),
                  "hold_notice": state.get("hold_notice", False),
                  "awaiting": _still_awaiting(state) if action == "reply" else None}
        await conn.execute("""
            update conversations set state=%s, last_activity_at=now(),
              status = case when status = 'escalated' then status else %s end,  -- only a person ends a handover
              intent=coalesce(case when %s in ('confirm_yes','confirm_no','thanks','greeting') then null else %s end, intent),
              issue_key=coalesce(%s, issue_key)
            where id=%s""",
            (Jsonb(cstate), conv_status, state.get("intent"), state.get("intent"), _issue_key(state),
             ctx.conversation_id))
        if message_id and not ctx.is_test and delivery.is_queued(state["channel"]):
            await enqueue(conn, ctx.tenant_id, "deliver_reply", {"message_id": message_id})
    state["final"] = {"text": text, "action": action, "verdict": verdict, "status": status,
                      "citations": citations, "latency_ms": latency, "message_id": message_id}
    # 'reply.done' with no text ends the turn on the customer's screen without an empty bubble.
    await ctx.emit({"type": "reply" if text else "reply.done", "text": text, "action": action, "verdict": verdict,
                    "citations": citations, "status": status, "message_id": message_id,
                    "approval": state.get("pending_approval")})


def _still_awaiting(state: dict) -> str | None:
    """The request whose missing detail we asked for. A policy question in between does not close it."""
    if state.get("draft_kind") == "ask":
        return state.get("intent")
    return state.get("awaiting") if state.get("intent") == "policy_question" else None


def _issue_key(state: dict) -> str | None:
    intent = state.get("intent")
    if intent in (None, "confirm_yes", "confirm_no", "thanks", "greeting", "out_of_scope"):
        return None
    if intent == "policy_question":
        # Different questions are different issues: key on the policy section that answered it.
        src = (state.get("sources") or [{}])[0]
        topic = (src.get("heading") or src.get("title") or "").lower().replace(" ", "_")
        return f"{intent}:{topic}" if topic else None
    ref = state["facts"].get("order_id") or (state["facts"].get("subscription") or {}).get("subscription_id") or ""
    return f"{intent}:{ref}" if ref else intent


async def step_respond(ctx: TurnContext, state: dict, trace: dict) -> str | None:
    draft = state["draft"]
    srcs = {s["chunk_id"]: s for s in state.get("sources") or []}
    cites = [{"chunk_id": c, "title": srcs[c]["title"], "heading": srcs[c].get("heading")}
             for c in draft.get("citations", []) if c in srcs]
    parked = bool(state.get("pending_approval"))
    await _finish(ctx, state, text=draft["reply"], action="reply", verdict="approve",
                  status="awaiting_approval" if parked else "completed",
                  conv_status="awaiting_approval" if parked else "active", citations=cites)
    trace.update(kind="respond", summary="Reply sent" + (" · awaiting human approval" if parked else ""),
                 output={"reply": draft["reply"], "citations": cites})
    return None


async def step_blocked(ctx: TurnContext, state: dict, trace: dict) -> str | None:
    await _finish(ctx, state, text=SAFE_DECLINE, action="blocked", verdict="block", status="completed",
                  conv_status="active", extra_meta={"block": state.get("block")})
    trace.update(kind="respond", summary="Draft blocked; safe reply sent instead",
                 output={"reply": SAFE_DECLINE, "block": state.get("block")})
    return None


async def _hand_off(conn: AsyncConnection, ctx: TurnContext, esc: dict) -> None:
    cfg = ctx.config.get("handoff", {})
    transcript = await fetch_all(conn, "select role, content, created_at from messages where conversation_id=%s "
                                       "order by created_at", (ctx.conversation_id,))
    conv = await fetch_one(conn, "select customer_id from conversations where id=%s", (ctx.conversation_id,))
    h = await fetch_one(conn, """
        insert into handoffs (tenant_id, conversation_id, customer_id, reason_code, reason, transcript, destination)
        values (%s,%s,%s,%s,%s,%s,%s) returning id""",
        (ctx.tenant_id, ctx.conversation_id, conv["customer_id"], esc["code"], esc["reason"],
         Jsonb(transcript), cfg.get("destination", "help desk queue")))
    if not ctx.is_test:
        await enqueue(conn, ctx.tenant_id, "deliver_handoff",
                      {"handoff_id": str(h["id"]), "webhook_url": cfg.get("webhook_url")})


async def step_escalate(ctx: TurnContext, state: dict, trace: dict) -> str | None:
    esc = state.get("escalation") or {"code": "unknown", "reason": "Escalated"}
    dest = ctx.config.get("handoff", {}).get("destination", "help desk queue")
    state["pending_action"] = None
    await _finish(ctx, state, text=state.get("escalation_text") or ESCALATION_MESSAGE, action="escalate",
                  verdict=(state.get("review") or {}).get("verdict"),
                  status="escalated", conv_status="escalated", extra_meta={"escalation": esc}, handoff=esc)
    trace.update(kind="escalation", summary=f"Escalated to {dest}: {esc['code']}", output=esc)
    return None


async def step_hold(ctx: TurnContext, state: dict, trace: dict) -> str | None:
    """Keep the message for the person who has the conversation; tell the customer so, once."""
    text = "" if state.get("hold_notice") else HOLD_MESSAGE
    state["hold_notice"] = True
    await _finish(ctx, state, text=text, action="held", verdict=None, status="completed", conv_status="escalated")
    trace.update(kind="escalation", summary="A person has this conversation; the message was added for them",
                 input={"message": state["message"]["content"]}, output={"reply": text})
    return None


STEPS: dict[str, Callable[[TurnContext, dict, dict], Awaitable[str | None]]] = {
    "hold": step_hold,
    "triage": step_triage,
    "retrieve": step_retrieve,
    "act": step_act,
    "execute_pending": step_execute_pending,
    "execute_approved": step_execute_approved,
    "draft": step_draft,
    "supervise": step_supervise,
    "reply_rules": step_reply_rules,
    "respond": step_respond,
    "blocked": step_blocked,
    "escalate": step_escalate,
}
