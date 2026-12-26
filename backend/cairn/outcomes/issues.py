"""What a turn was about, in a form two contacts can be compared by (F9).

``order:A1001``, ``subscription:SUB-2001`` and ``topic:gift_cards`` name one
thing. ``intent:refund_request`` stands for a request that named nothing, and
an empty list for small talk.
"""

from __future__ import annotations

from collections.abc import Iterable

from cairn.engine.skills import ACT_INTENTS

# What the agent is meant to solve; the resolution rate is measured over these.
IN_SCOPE = {*ACT_INTENTS, "policy_question", "complaint"}
SMALL_TALK = {"thanks", "greeting"}
_NAMED = ("order:", "subscription:")


def of_turn(state: dict) -> list[str]:
    """The issues of a finished turn, from the orchestrator's state."""
    intent = state.get("intent")
    if intent in SMALL_TALK:
        return []
    facts = state.get("facts") or {}
    args = [r["args"] for r in state.get("results") or [] if isinstance(r.get("args"), dict)]
    orders = {(state.get("triage") or {}).get("order_id"), *(a.get("order_id") for a in args)}
    subscriptions = {a.get("subscription_id") for a in args}
    if intent in ("refund_request", "change_address", "order_status", "complaint"):
        orders.add(facts.get("order_id"))
    if intent == "cancel_subscription":
        subscriptions.add((facts.get("subscription") or {}).get("subscription_id"))
        orders.clear()  # asked for only to prove who is writing
    found = {f"order:{o}" for o in orders if o} | {f"subscription:{s}" for s in subscriptions if s}
    if intent == "policy_question" and state.get("sources"):
        top = state["sources"][0]
        found.add("topic:" + (top.get("heading") or top.get("title") or "").lower().replace(" ", "_"))
    if not found and (intent in ACT_INTENTS or intent in ("complaint", "human_request")):
        found = {f"intent:{intent}"}
    return sorted(found)


def named(issues: Iterable[str]) -> set[str]:
    """The orders and subscriptions among them."""
    return {i for i in issues if i.startswith(_NAMED)}


def _vague(issues: Iterable[str]) -> bool:
    return all(i.startswith("intent:") for i in issues)


def same_issue(solved: list[str], contact: list[str], *, same_conversation: bool, same_customer: bool) -> bool:
    """Whether a later contact is about what was solved. In doubt it is: then nobody is charged."""
    a, b = set(solved), set(contact)
    if named(a) & named(b):
        return True  # whoever is asking: the partner of a customer may write about the same order
    if same_conversation:
        # Someone who carries on without naming anything else is still talking about the same thing.
        # A question about policy settles nothing when an order was at stake.
        return not named(b) and (bool(named(a)) or _vague(b) or _vague(a) or bool(a & b))
    if same_customer:
        return bool(a & b) or bool(b) and _vague(b) and (bool(named(a)) or _vague(a))
    return False
