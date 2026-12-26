"""The tool layer: how the agent acts in a customer's systems, safely (F5).

Every external action is an MCP tool with strict input and output schemas.
On each call, in order:

1. arguments are validated against the tool's input schema, whatever the
   model asked for;
2. for a write, the record it names is loaded fresh, so rules judge the
   order or subscription the call will really touch;
3. the rule engine evaluates the call (no model on that path);
4. high-tier tools, and any call a rule marks ``require_approval``, wait
   for a named human approver;
5. the call is committed as ``executing`` before it leaves, and its result
   afterwards, so a crash can never hide an action. No transaction is open
   while the outside system works;
6. a write carries an idempotency key, so a retry never acts twice. A write
   whose result never came back is ``unknown``: not done, not failed.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import jsonschema
from psycopg import AsyncConnection

from cairn.db.core import Jsonb, fetch_all, fetch_one, tenant_tx
from cairn.db.locks import exclusive
from cairn.rules.engine import Decision, Rule, evaluate, record_decision
from cairn.security.pii import redact_cards
from cairn.tools.transport import CallRejected, Transport, choose


@dataclass
class ToolSpec:
    name: str
    title: str
    description: str
    input_schema: dict
    output_schema: dict
    risk_tier: str
    requires_approval: bool
    is_write: bool
    server_url: str
    pap_exposed: bool = False
    integration: str = ""
    credential: tuple[bytes, bytes] | None = None

    @classmethod
    def from_row(cls, r: dict) -> ToolSpec:
        cred = None
        if r.get("credential_ciphertext"):
            cred = (bytes(r["credential_ciphertext"]), bytes(r["credential_wrapped_key"]))
        return cls(
            name=r["name"], title=r["title"], description=r["description"],
            input_schema=r["input_schema"], output_schema=r["output_schema"],
            risk_tier=r["risk_tier"], requires_approval=r["requires_approval"],
            is_write=r["is_write"], server_url=r["server_url"], pap_exposed=r["pap_exposed"],
            integration=r["integration"], credential=cred,
        )

    @property
    def needs_human(self) -> bool:
        return self.risk_tier == "high" or self.requires_approval

    def prompt_view(self) -> dict:
        return {"name": self.name, "description": self.description, "input_schema": self.input_schema,
                "writes": self.is_write, "risk_tier": self.risk_tier}


@dataclass
class ToolOutcome:
    status: str  # succeeded | failed | unknown | refused | pending_approval | denied | proposed
    call_id: str | None = None
    output: dict | None = None
    error: str | None = None
    decision: Decision | None = None
    reason: str = ""
    latency_ms: int = 0
    deduplicated: bool = False
    customer_message: str | None = None
    record: dict = field(default_factory=dict)  # what the rules judged, e.g. {"order": {...}}


# Picks the transport for one tool; the orchestrator passes one that keeps test traffic in the sandbox.
TransportFor = Callable[[ToolSpec], Transport]


def _live(spec: ToolSpec) -> Transport:
    return choose(spec, is_test=False)


async def load_tools(conn: AsyncConnection) -> dict[str, ToolSpec]:
    rows = await fetch_all(conn, "select * from tools where enabled order by name")
    return {r["name"]: ToolSpec.from_row(r) for r in rows}


# Free text the model words differently each time; it does not make a request a different request.
FREE_TEXT = {"reason"}


def idempotency_key(scope: str, tool: str, args: dict) -> str:
    """One key per ``scope`` (a customer's confirmation, or a caller's request) and what it asks for."""
    canon = json.dumps({k: v for k, v in args.items() if k not in FREE_TEXT}, sort_keys=True, separators=(",", ":"))
    return "idem_" + hashlib.sha256(f"{scope}|{tool}|{canon}".encode()).hexdigest()[:40]


class SchemaError(ValueError):
    pass


def validate_args(spec: ToolSpec, args: dict) -> None:
    try:
        jsonschema.validate(args, spec.input_schema)
    except jsonschema.ValidationError as e:
        raise SchemaError(f"{spec.name}: {e.message}") from e


# ------------------------------------------------- the record a write touches

@dataclass(frozen=True)
class Target:
    fact: str                               # where rules find the record
    read_tool: str
    query: Callable[[dict, dict], dict]     # (call args, customer) -> read tool args


TARGETS: dict[str, Target] = {
    "order_id": Target("order", "lookup_order", lambda args, customer: {"order_id": args["order_id"]}),
    # Looked up from the customer's side: only their own membership can match the one named.
    "subscription_id": Target("subscription", "lookup_subscription",
                              lambda args, customer: {"email": customer.get("email")}),
}
RECORD_UNAVAILABLE = ("I couldn't check that record just now, so I haven't made any changes. "
                      "Please double-check the number, or try again in a moment.")


class TargetUnavailable(RuntimeError):
    pass


async def _load_target(tenant_id, args: dict, rule_context: dict, transport_for: TransportFor) -> dict:
    """Fresh records for every id the call names. Raises when one cannot be read: no record, no write."""
    record: dict[str, dict] = {}
    for arg, target in TARGETS.items():
        if arg not in args:
            continue
        query = target.query(args, rule_context.get("customer") or {})
        if not all(query.values()):
            record[target.fact] = {}
            continue
        async with tenant_tx(tenant_id) as conn:
            spec = (await load_tools(conn)).get(target.read_tool)
        if spec is None:
            raise TargetUnavailable(f"{target.read_tool} is not available")
        try:
            out, is_error = await transport_for(spec).call(spec, query, "read_" + uuid.uuid4().hex, tenant_id)
            if not is_error:
                jsonschema.validate(out, spec.output_schema)
        except Exception as e:  # noqa: BLE001 - whatever went wrong, the rules have nothing to judge
            raise TargetUnavailable(f"{target.read_tool}: {type(e).__name__}: {e}"[:300]) from e
        if is_error or (arg == "order_id" and out.get(arg) != args[arg]):
            raise TargetUnavailable(f"{target.read_tool}: {out.get('error') or 'returned another record'}")
        record[target.fact] = out
    return record


@asynccontextmanager
async def _one_at_a_time(tenant_id, spec: ToolSpec, args: dict, key: str) -> AsyncIterator[None]:
    """Writes to one record queue up, so each is judged after the one before it."""
    if not spec.is_write:
        yield
        return
    what = next((f"{a}:{args[a]}" for a in TARGETS if a in args), key)
    async with exclusive(f"write:{tenant_id}:{what}"):
        yield


# ----------------------------------------------------------------- the trail

_INSERT = """
    insert into tool_calls (tenant_id, conversation_id, customer_id, turn_id, tool_name, risk_tier,
      input, idempotency_key, status, error, source, completed_at)
    values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, case when %s then now() end)"""


async def _insert(conn, tenant_id, spec: ToolSpec, args, key, ids: dict, source: str, status: str,
                  error: str | None = None, on_conflict: str = "") -> dict:
    return await fetch_one(conn, _INSERT + on_conflict + " returning *",
                           (tenant_id, ids.get("conversation_id"), ids.get("customer_id"), ids.get("turn_id"),
                            spec.name, spec.risk_tier, Jsonb(args), key, status, error, source, status == "refused"))


async def _refuse(tenant_id, spec, args, key, ids, source, *, error: str, reason: str, trail: str,
                  decision: Decision | None = None, message: str | None = None, record: dict | None = None,
                  ) -> ToolOutcome:
    async with tenant_tx(tenant_id) as conn:
        row = await _insert(conn, tenant_id, spec, args, f"{key}:refused:{uuid.uuid4().hex[:6]}", ids, source,
                            "refused", trail)
    return ToolOutcome("refused", str(row["id"]), error=error, decision=decision, reason=reason,
                       customer_message=message, record=record or {})


# ------------------------------------------------------------------ requests

async def _judge(tenant_id, spec, args, *, rules, rule_context, ids, key, source, transport_for,
                 ) -> ToolOutcome | tuple[Decision, dict]:
    """Load what the call touches and apply the rules to it. Returns a refusal, or the decision."""
    record: dict = {}
    if spec.is_write:
        try:
            record = await _load_target(tenant_id, args, rule_context, transport_for)
        except TargetUnavailable as e:
            return await _refuse(tenant_id, spec, args, key, ids, source, error=str(e), reason="target_unavailable",
                                 trail=f"record: {e}", message=RECORD_UNAVAILABLE)
    context = {**rule_context, **record, "tool": spec.name, "args": args}
    decision = evaluate(rules, "tool_call", context, tool=spec.name)
    async with tenant_tx(tenant_id) as conn:
        await record_decision(conn, tenant_id, ids, decision, "tool_call", spec.name, context)
    if decision.blocked:
        blocks = [f for f in decision.firings if f.outcome == "block"]
        error = "; ".join(f.message or f.name for f in blocks)
        return await _refuse(tenant_id, spec, args, key, ids, source, error=error, reason="rule_block",
                             trail=f"rule: {error}", decision=decision, record=record,
                             message=" ".join(f.message for f in blocks if f.message) or None)
    return decision, record


async def request_tool(
    conn: AsyncConnection | None, tenant_id: uuid.UUID, spec: ToolSpec, args: dict, *,
    rules: list[Rule], rule_context: dict, ids: dict, scope: str, source: str = "agent",
    transport_for: TransportFor = _live, propose: bool = False,
) -> ToolOutcome:
    """Validate, load the record, check rules, then run the call or park it for approval.

    ``scope`` names one request: the same scope and arguments act once, a new scope acts again.
    ``propose`` stops before acting, so a customer is never asked to confirm what policy forbids.
    ``conn`` is not used: each step commits on its own. Callers should pass None and hold no
    transaction of their own across this call.
    """
    args = redact_cards(args)  # an outside agent's call does not pass through the message intake
    key = idempotency_key(scope, spec.name, args) if spec.is_write else "read_" + uuid.uuid4().hex
    try:
        validate_args(spec, args)
    except SchemaError as e:
        return await _refuse(tenant_id, spec, args, key, ids, source, error=str(e), reason="schema_invalid",
                             trail=f"schema: {e}")

    async with _one_at_a_time(tenant_id, spec, args, key):
        async with tenant_tx(tenant_id) as tx:
            row = await fetch_one(tx, "select * from tool_calls where idempotency_key=%s", (key,))
        if row and (settled := _settled(row)):
            return settled
        if row and row["status"] in IN_DOUBT:
            # Already sent once, so the rules had their say; asking again with the same key tells us how it ended.
            return await _run(tenant_id, spec, args, key=key, ids=ids, source=source, transport_for=transport_for)
        judged = await _judge(tenant_id, spec, args, rules=rules, rule_context=rule_context, ids=ids, key=key,
                              source=source, transport_for=transport_for)
        if isinstance(judged, ToolOutcome):
            return judged
        decision, record = judged
        if propose:
            return ToolOutcome("proposed", decision=decision, record=record,
                               reason="approval" if spec.needs_human or decision.needs_approval else "")
        if (spec.needs_human or decision.needs_approval) and not (row and row["approver_label"]):
            async with tenant_tx(tenant_id) as tx:
                row = await _insert(tx, tenant_id, spec, args, key, ids, source, "pending_approval")
            return ToolOutcome("pending_approval", str(row["id"]), decision=decision, record=record,
                               reason="high_risk_tool" if spec.needs_human else "rule_requires_approval")
        out = await _run(tenant_id, spec, args, key=key, ids=ids, source=source, transport_for=transport_for)
    out.decision, out.record = decision, record
    return out


# Sent, but the answer never arrived (the process died, or the call timed out).
IN_DOUBT = ("executing", "unknown")


def _settled(row: dict) -> ToolOutcome | None:
    """The answer to a repeated request that already has one."""
    call_id = str(row["id"])
    if row["status"] == "succeeded":
        return ToolOutcome("succeeded", call_id, output=row["output"], deduplicated=True)
    if row["status"] in ("pending_approval", "approved"):
        return ToolOutcome("pending_approval", call_id, reason="awaiting_approval", deduplicated=True)
    if row["status"] == "denied":
        return ToolOutcome("denied", call_id, reason=row["decision_note"] or "", deduplicated=True)
    return None


async def execute(
    conn: AsyncConnection | None, tenant_id: uuid.UUID, spec: ToolSpec, args: dict, *, key: str, ids: dict,
    source: str = "agent", transport_for: TransportFor = _live,
) -> ToolOutcome:
    """Run a call whose rules were already checked. Refuses a human-gated call with no recorded approval."""
    async with _one_at_a_time(tenant_id, spec, args, key):
        async with tenant_tx(tenant_id) as tx:
            row = await fetch_one(tx, "select * from tool_calls where idempotency_key=%s", (key,))
        if row and row["status"] == "succeeded":
            return ToolOutcome("succeeded", str(row["id"]), output=row["output"], deduplicated=True)
        if spec.needs_human and not (row and row["approver_label"] and row["status"] not in ("denied", "failed")):
            return await _refuse(tenant_id, spec, args, key, ids, source, error="approval required",
                                 reason="missing_approval", trail="approval required: no approver recorded")
        return await _run(tenant_id, spec, args, key=key, ids=ids, source=source, transport_for=transport_for)


async def execute_approved(
    tenant_id: uuid.UUID, call_id: uuid.UUID | str, *, rules: list[Rule], rule_context: dict, ids: dict,
    transport_for: TransportFor = _live,
) -> ToolOutcome:
    """Run a call a person approved. The world may have moved on since they were asked, so the tool
    must still be enabled and the rules must still allow it. Safe to repeat after a crash."""
    async with tenant_tx(tenant_id) as tx:
        call = await fetch_one(tx, "select * from tool_calls where id=%s", (call_id,))
        spec = (await load_tools(tx)).get(call["tool_name"])
        if spec is None and call["status"] == "approved":
            return await _withdraw(tx, call_id, ToolOutcome(
                "refused", error=f"{call['tool_name']} is switched off", reason="tool_unavailable"))
    if spec is None:
        return ToolOutcome("unknown" if call["status"] in IN_DOUBT else call["status"], str(call_id), output=call["output"], error=call["error"])
    args, key = call["input"], call["idempotency_key"]
    async with _one_at_a_time(tenant_id, spec, args, key):
        async with tenant_tx(tenant_id) as tx:
            call = await fetch_one(tx, "select * from tool_calls where id=%s", (call_id,))
        if not call["approver_label"] or call["status"] not in ("approved", *IN_DOUBT):
            return ToolOutcome(call["status"], str(call_id), output=call["output"], error=call["error"],
                               deduplicated=True)
        if call["status"] == "approved":  # once it has been sent, only the same key can tell us how it ended
            judged = await _judge(tenant_id, spec, args, rules=rules, rule_context=rule_context, ids=ids, key=key,
                                  source=call["source"], transport_for=transport_for)
            if isinstance(judged, ToolOutcome):
                async with tenant_tx(tenant_id) as tx:
                    return await _withdraw(tx, call_id, judged)
        return await _run(tenant_id, spec, args, key=key, ids=ids, source=call["source"], transport_for=transport_for)


async def _withdraw(conn: AsyncConnection, call_id, out: ToolOutcome) -> ToolOutcome:
    """An approved call that no longer may run ends as refused, with the reason on its own row."""
    await conn.execute("update tool_calls set status='refused', error=%s, completed_at=now() where id=%s",
                       (out.error, call_id))
    out.call_id = str(call_id)
    return out


async def settle(tenant_id: uuid.UUID, call_id: uuid.UUID | str) -> ToolOutcome | None:
    """Find out how a call ended whose process died while it was out. The rules already allowed it."""
    async with tenant_tx(tenant_id) as tx:
        call = await fetch_one(tx, "select * from tool_calls where id=%s", (call_id,))
        row = await fetch_one(tx, "select * from tools where name=%s", (call["tool_name"],))
    if row is None:
        return None
    spec, key = ToolSpec.from_row(row), call["idempotency_key"]
    async with _one_at_a_time(tenant_id, spec, call["input"], key):
        async with tenant_tx(tenant_id) as tx:
            call = await fetch_one(tx, "select * from tool_calls where id=%s", (call_id,))
        if call["status"] != "executing":
            return None
        return await _run(tenant_id, spec, call["input"], key=key, ids={}, source=call["source"], transport_for=_live)


async def _run(tenant_id, spec: ToolSpec, args: dict, *, key: str, ids: dict, source: str,
               transport_for: TransportFor) -> ToolOutcome:
    async with tenant_tx(tenant_id) as conn:
        before = await fetch_one(conn, "select status from tool_calls where idempotency_key=%s", (key,))
        row = await _insert(conn, tenant_id, spec, args, key, ids, source, "executing", on_conflict="""
            on conflict (tenant_id, idempotency_key) do update set status='executing', error=null""")
    t0 = time.perf_counter()
    status, output, error = await _send(tenant_id, spec, row["input"], key, transport_for(spec),
                                        in_doubt=bool(before) and before["status"] in IN_DOUBT)
    latency = int((time.perf_counter() - t0) * 1000)
    async with tenant_tx(tenant_id) as conn:
        await conn.execute(
            "update tool_calls set status=%s, output=%s, error=%s, latency_ms=%s, completed_at=now() where id=%s",
            (status, Jsonb(output) if output is not None else None, error, latency, row["id"]))
    return ToolOutcome(status, str(row["id"]), output=output, error=error, latency_ms=latency)


async def _send(tenant_id, spec: ToolSpec, args: dict, key: str, transport: Transport, *, in_doubt: bool,
                ) -> tuple[str, dict | None, str | None]:
    """Returns (status, output, error). A write that may have happened is retried once with its key;
    from then on only a success is proof of anything (``in_doubt``)."""
    unclear = "unknown" if spec.is_write else "failed"
    for last in (False, True):
        try:
            output, is_error = await transport.call(spec, args, key, tenant_id)
        except CallRejected as e:
            return "unknown" if in_doubt else "failed", None, str(e)[:500]
        except Exception as e:  # noqa: BLE001 - every failure is recorded, then surfaced
            if last or not spec.is_write:
                return unclear, None, f"{type(e).__name__}: {e}"[:500]
            in_doubt = True
            continue
        if is_error:
            return "unknown" if in_doubt else "failed", output, str(output.get("error") or "the tool reported an error")[:500]
        try:
            jsonschema.validate(output, spec.output_schema)
        except jsonschema.ValidationError as e:
            return unclear, output, f"unexpected result: {e.message}"[:500]
        return "succeeded", output, None
    raise AssertionError("unreachable")
