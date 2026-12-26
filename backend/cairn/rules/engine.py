"""Hard business rules in code (F4).

A rule fires when its ``condition`` evaluates truthy for the event context.
Outcomes, from least to most restrictive: allow, warn, require_approval, block.
The most restrictive outcome of all firing rules wins.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from psycopg import AsyncConnection

from cairn.db.core import Jsonb, fetch_all
from cairn.rules import jsonlogic
from cairn.security.pii import mask_obj

OUTCOME_RANK = {"allow": 0, "warn": 1, "require_approval": 2, "block": 3}


@dataclass
class Rule:
    rule_key: str
    version: int
    name: str
    event: str
    condition: Any
    outcome: str
    message: str = ""
    tool: str | None = None
    severity: str = "high"
    fixtures: list[dict] = field(default_factory=list)
    description: str = ""

    def applies(self, event: str, tool: str | None) -> bool:
        return self.event == event and (self.tool is None or self.tool == tool)

    @classmethod
    def from_row(cls, r: dict) -> Rule:
        return cls(
            rule_key=r["rule_key"], version=r["version"], name=r["name"], event=r["event"],
            condition=r["condition"], outcome=r["outcome"], message=r.get("message") or "",
            tool=r.get("tool"), severity=r.get("severity") or "high",
            fixtures=r.get("fixtures") or [], description=r.get("description") or "",
        )


@dataclass
class Firing:
    rule_key: str
    rule_version: int
    name: str
    outcome: str
    message: str


@dataclass
class Decision:
    outcome: str
    firings: list[Firing]
    evaluated: list[str]
    versions: dict[str, int] = field(default_factory=dict)

    @property
    def blocked(self) -> bool:
        return self.outcome == "block"

    @property
    def needs_approval(self) -> bool:
        return self.outcome == "require_approval"

    def as_dict(self) -> dict:
        return {
            "outcome": self.outcome,
            "evaluated": self.evaluated,
            "fired": [f.__dict__ for f in self.firings],
        }


def evaluate(rules: list[Rule], event: str, context: dict, tool: str | None = None) -> Decision:
    outcome = "allow"
    firings: list[Firing] = []
    evaluated: list[str] = []
    versions: dict[str, int] = {}
    for rule in sorted(rules, key=lambda r: r.rule_key):
        if not rule.applies(event, tool):
            continue
        evaluated.append(rule.rule_key)
        versions[rule.rule_key] = rule.version
        try:
            fired = jsonlogic._truthy(jsonlogic.apply(rule.condition, context))
        except Exception:  # noqa: BLE001 - a rule that cannot be evaluated counts as broken, not as passed
            fired = True
        if fired:
            firings.append(Firing(rule.rule_key, rule.version, rule.name, rule.outcome, rule.message))
            if OUTCOME_RANK[rule.outcome] > OUTCOME_RANK[outcome]:
                outcome = rule.outcome
    return Decision(outcome, firings, evaluated, versions)


async def record_decision(conn: AsyncConnection, tenant_id: uuid.UUID, ids: dict, decision: Decision, event: str,
                          tool: str | None, context: dict) -> None:
    """Put every rule that was evaluated, and what it saw, on the trail."""
    fired = {f.rule_key: f for f in decision.firings}
    for key in decision.evaluated:
        f = fired.get(key)
        await conn.execute("""
            insert into rule_decisions (tenant_id, conversation_id, customer_id, turn_id, rule_key, rule_version,
              event, tool, outcome, message, context)
            values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (tenant_id, ids.get("conversation_id"), ids.get("customer_id"), ids.get("turn_id"), key,
             decision.versions[key], event, tool, f.outcome if f else "allow", f.message if f else "",
             Jsonb(mask_obj(context))))


def run_fixtures(rule: Rule) -> list[dict]:
    """Each fixture: {"name", "context", "expect": true|false}. Returns failures."""
    failures = []
    try:
        jsonlogic.validate(rule.condition)
    except jsonlogic.RuleSyntaxError as e:
        return [{"fixture": "(syntax)", "error": str(e)}]
    if not rule.fixtures:
        return [{"fixture": "(none)", "error": "a rule needs at least one fixture before it can be published"}]
    for fx in rule.fixtures:
        try:
            got = jsonlogic._truthy(jsonlogic.apply(rule.condition, fx.get("context", {})))
        except Exception as e:  # noqa: BLE001 - surface any evaluation error as a failure
            failures.append({"fixture": fx.get("name", "?"), "error": str(e)})
            continue
        if got != bool(fx.get("expect")):
            failures.append({
                "fixture": fx.get("name", "?"),
                "error": f"expected the rule to {'fire' if fx.get('expect') else 'not fire'}, but it "
                         f"{'fired' if got else 'did not fire'}",
            })
    return failures


async def load_active_rules(conn: AsyncConnection) -> list[Rule]:
    """Latest published, enabled version of each rule key."""
    rows = await fetch_all(conn, """
        select distinct on (rule_key) *
        from rules where status = 'published'
        order by rule_key, version desc
    """)
    return [Rule.from_row(r) for r in rows if r["enabled"]]
