"""What the person in a conversation may see of the records behind it.

Anyone who knows an order number can ask where the parcel is. Who bought
what, for how much and where it goes is for the verified owner only. The
model never receives the rest, and the supervisor blocks a reply that
contains it.
"""

from __future__ import annotations

# Fields a carrier's tracking page would show anyone. Everything else, including
# fields a future integration adds, is withheld until the owner is verified.
ORDER_PUBLIC = ("order_id", "status", "carrier", "tracking", "eta", "placed_at", "delivered_at", "days_since_delivery")
SUBSCRIPTION_PUBLIC = ("status",)


def _is_verified_as(facts: dict, email: str | None) -> bool:
    return bool(facts.get("verified") and email and email.lower() == (facts.get("email") or "").lower())


def owns_order(facts: dict, order: dict | None) -> bool:
    return _is_verified_as(facts, (order or {}).get("customer_email"))


def _order(facts: dict, order: dict | None) -> dict | None:
    return order if not order or owns_order(facts, order) else {k: order[k] for k in ORDER_PUBLIC if k in order}


def _subscription(facts: dict, sub: dict | None, email: str | None) -> dict | None:
    if not sub or _is_verified_as(facts, email):
        return sub
    return {k: sub[k] for k in SUBSCRIPTION_PUBLIC if k in sub}


def visible_facts(facts: dict) -> dict:
    out = dict(facts)
    if "order" in facts:
        out["order"] = _order(facts, facts["order"])
    if "subscription" in facts:
        out["subscription"] = _subscription(facts, facts["subscription"], facts.get("subscription_email"))
    return out


def visible_results(facts: dict, results: list[dict]) -> list[dict]:
    out = []
    for r in results:
        if r["tool"] == "lookup_order" and r.get("output"):
            r = {**r, "output": _order(facts, r["output"])}
        elif r["tool"] == "lookup_subscription" and r.get("output"):
            r = {**r, "output": _subscription(facts, r["output"], (r.get("args") or {}).get("email"))}
        out.append(r)
    return out


def withheld(state: dict) -> list[str]:
    """Values from looked-up orders that must not appear in a reply to this person."""
    facts = state["facts"]
    orders = [facts.get("order")] + [r.get("output") for r in state.get("results", []) if r["tool"] == "lookup_order"]
    said = " ".join([state["message"]["content"], *(h["content"] for h in state["history"] if h["role"] == "customer")])
    out: list[str] = []
    for o in orders:
        if o and not owns_order(facts, o):
            # The street is enough to recognise an address, however the rest is written.
            out += [(o.get("shipping_address") or "").split(",")[0], o.get("customer_email") or ""]
            out += [i.get("name") or "" for i in o.get("items") or [] if isinstance(i, dict)]
    return [v for v in dict.fromkeys(out) if v and v.lower() not in said.lower()]
