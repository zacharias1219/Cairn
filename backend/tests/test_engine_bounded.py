"""Text and patterns written by strangers cannot tie up the service."""

from __future__ import annotations

import time

import pytest

from cairn.engine.skills import sandbox_triage
from cairn.rules import jsonlogic
from cairn.rules.engine import Rule, evaluate
from cairn.security.pii import Tokenizer, mask_text, redact_cards
from cairn.supervisor import detectors as d

from .helpers import new_conversation, say

N = 65536
HOSTILE = {
    "one long word": "a" * N, "digits": "1" * N, "spaced digits": "4 " * (N // 2), "dotted": "a." * (N // 2),
    "spaces after order": "order" + " " * N + "x", "orders": "order " * (N // 6), "spaces": " " * N,
    "cancel": "cancel " * (N // 7), "change": "change " * (N // 7), "address to": "address to " * (N // 11),
    "to": "address " + "to " * (N // 3), "emails": " ".join(f"u{i}@ex.co" for i in range(N // 12)),
    "half emails": "a@" * (N // 2), "streets": "1 A " * (N // 4), "you can": "you can return " * (N // 15),
    "system": "system" + " " * N, "brackets": "[EMAIL_1" * (N // 8), "commas": "1," * (N // 2),
    "sentences": "We offer it. " * (N // 13),
}


def _tokens(text: str) -> None:
    tok = Tokenizer()
    tok.know("NAME", "Maya Chen")
    tok.protect(text)
    Tokenizer.from_state(tok.to_state()).protect([text, text])  # the next turn sees it again as history


CHECKS = {
    "injection": d.detect_injection, "mask": mask_text, "cards": redact_cards, "tokens": _tokens,
    "triage": lambda t: sandbox_triage(t, pending_action={"tool": "x"}, awaiting="order_status"),
    "sensitive": lambda t: d.detect_sensitive(t, [{"name": "x", "keywords": ["small claims", "sue"]}]),
    "figures": lambda t: d.check_grounded_figures(t, t),
    "claims": lambda t: d.check_claim_support(t, ["We offer returns within 30 days."], True),
    "actions": lambda t: d.check_action_claims(t, set()), "pii": lambda t: d.check_pii(t, {"a@b.co"}, ["22 Pine St"]),
    "leak": lambda t: d.check_prompt_leak(t, ["You write replies for the agent and never say so"]),
    "tone": lambda t: d.check_tone(t, {}), "commitments": lambda t: d.check_commitments(t, []),
    "compliance": lambda t: d.check_injection_compliance(t, False),
}


@pytest.mark.parametrize("check", CHECKS)
def test_64_kilobytes_of_anything_is_handled_quickly(check):
    slow = {}
    for name, text in HOSTILE.items():
        t0 = time.perf_counter()
        CHECKS[check](text)
        if (took := time.perf_counter() - t0) > 1.0:
            slow[name] = round(took, 2)
    assert not slow


def _rule(pattern: str) -> dict:
    return {"matches": [{"var": "reply"}, pattern]}


def _blocks(pattern: str) -> Rule:
    return Rule("r", 1, "R", "reply", _rule(pattern), "block")


@pytest.mark.parametrize("pattern", [
    r"(a+)+$", r"(a|a)*b", r"(\w+\s?)*!", r"a*a*a*a*b", r"(.*)(.*)(.*)x", r"(a)\1", "(.{0,90}x){0,9}y", "a" * 600, "(",
])
def test_a_costly_or_broken_pattern_cannot_be_saved(pattern):
    with pytest.raises(jsonlogic.RuleSyntaxError):
        jsonlogic.validate(_rule(pattern))


@pytest.mark.parametrize("pattern, text, hit", [
    (r"\bfree\s+gift\b", "you get a FREE  gift", True), (r"\b(lawsuit|attorney)s?\b", "my attorneys", True),
    (r"^thanks\b.*\brefund", "Thanks for the refund", True), (r"\$\d{3,}", "it is $20", False),
    (r"\d+% off", "10% off", True), (r"\brefund\b.*\bwithin\s+\d+\s+days", "a refund within 30 days", True),
    (r"(foo|bar)+!", "say foobar!", True), (r"(\w+\s)+today", "ships this today", True), (r"\bfree\b", "freedom", False), (r"order\s+a\d{4}$", "about order A1001", True),
])
def test_ordinary_patterns_still_work(pattern, text, hit):
    jsonlogic.validate(_rule(pattern))
    rule = _blocks(pattern)
    assert (evaluate([rule], "reply", {"reply": text}).outcome == "block") is hit


@pytest.mark.parametrize("pattern", [r"(a+)+$", r"\bcancel\b.*\bnow\b", r"\s+$", r"\w+@\w+"])
def test_a_rule_on_a_long_text_is_quick_and_errs_on_the_side_of_firing(pattern):
    """Also for a costly rule saved before such patterns were refused."""
    rule = _blocks(pattern)
    t0 = time.perf_counter()
    for text in ("a" * N + "!", "cancel " * (N // 7), " " * N + "x"):
        evaluate([rule], "reply", {"reply": text})
    assert time.perf_counter() - t0 < 2
    assert evaluate([_blocks(r"(a+)+$")], "reply", {"reply": "x"}).outcome == "block"


def test_a_match_far_into_a_long_text_is_found():
    rule = _blocks(r"\bfree gift\b")
    for at in (3990, 3996, 4000, 7999, 60000):
        assert evaluate([rule], "reply", {"reply": "x" * at + " free gift " + "y" * 9000}).outcome == "block", at


@pytest.mark.parametrize("text", ["emails", "streets", "orders", "sentences"])
async def test_a_huge_message_is_answered(acme, sandbox, text):
    cid = await new_conversation(acme)
    t0 = time.perf_counter()
    for message in (HOSTILE[text], "Is shipping free?"):
        await say(acme, cid, message)
    assert time.perf_counter() - t0 < 5
