"""Personal-data detection, masking and tokens.

Traces are masked by default (F10). Every model prompt carries tokens such
as ``[EMAIL_1]`` instead of the real value; the value is swapped back in at
the tool boundary and in the reply. Card numbers are different: nothing in
Cairn needs one, so ``redact_cards`` removes them before a message is stored.

Every pattern here runs on text a stranger wrote, so each is linear in its
input: a match can start only once per run, or its length is bounded.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

_UUID = re.compile(r"(?<![0-9a-f])[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?![0-9a-f])", re.I)
_LOCAL = "[A-Za-z0-9._%+-]"
EMAIL = re.compile(rf"(?<!{_LOCAL}){_LOCAL}++@[A-Za-z0-9.-]+\.[A-Za-z]{{2,}}\b")
_PHONE = re.compile(r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]?\d{3}[\s.-]?\d{4}(?!\w)")
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
_DIGIT_RUN = re.compile(r"\d(?:[ .\u00a0\u2013-]{0,2}\d){12,}+")
_DIGIT_GROUP = re.compile(r"\d+")

_KINDS = ("Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Lane|Ln|Drive|Dr|Court|Ct|Way|Place|Pl|Terrace|Parkway|Pkwy|"
          "Highway|Hwy|Circle|Cir|Square|Sq|Trail|Trl")
_UNIT = r"(?:,?\s{1,3}(?:[Aa]pt|[Aa]partment|[Uu]nit|[Ss]uite|[Ss]te|[Ff]loor|#)\.?\s{0,2}[\w-]{1,8})?"
_CITY = r"[A-Za-z][A-Za-z.'-]{1,20}(?:\s[A-Za-z][A-Za-z.'-]{1,20}){0,2}"
_ZIP = r"(?:[A-Za-z]{2}\s{1,3})?\d{5}(?:-\d{4})?\b"
# "22 Pine St, Denver": capitalised the way people write street names.
_STREET = re.compile(
    rf"(?<![\w$.-])\d{{1,6}}[A-Za-z]?\s{{1,3}}(?:(?:[A-Z]\.|[A-Z0-9][\w'’-]{{0,29}})\s{{1,3}}){{1,4}}?"
    rf"(?:{_KINDS}|{_KINDS.upper()})\b\.?{_UNIT}"
    rf"(?:,?\s{{1,3}}{_CITY},?\s{{1,3}}{_ZIP}"
    r"|,\s{0,3}[A-Z][A-Za-z.'-]{1,20}(?:\s[A-Z][A-Za-z.'-]{1,20}){0,2}(?:,\s{0,3}[A-Z]{2}\b)?)?")
# "22 pine st, denver, co 80203": any case, when a postcode confirms it is an address.
_POSTAL = re.compile(
    rf"(?<![\w$.-])\d{{1,6}}[a-z]?\s{{1,3}}(?:[\w.'’-]{{1,30}}\s{{1,3}}){{1,4}}?(?:{_KINDS})\b\.?{_UNIT}"
    rf",?\s{{1,3}}{_CITY},?\s{{1,3}}{_ZIP}|\bP\.?\s?O\.?\s?Box\s\d{{1,8}}\b", re.I)

CARD_REMOVED = "[card number removed]"
Span = tuple[int, int]


def _spans_of(*patterns: re.Pattern[str]) -> Callable[[str], Iterator[Span]]:
    return lambda text: (m.span() for p in patterns for m in p.finditer(text))


def _luhn(digits: str) -> bool:
    total = 0
    for i, c in enumerate(reversed(digits)):
        n = int(c) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def _cards(text: str) -> Iterator[Span]:
    """Card numbers, also when other digits stand right next to them ("order 1234 4242 4242...")."""
    for run in _DIGIT_RUN.finditer(text):
        groups = [m.span() for m in _DIGIT_GROUP.finditer(text, *run.span())]
        i = 0
        while i < len(groups):
            digits, found = "", None
            for j in range(i, min(i + 19, len(groups))):
                digits += text[slice(*groups[j])]
                if len(digits) > 19:
                    break
                if len(digits) >= 13 and digits[0] in "23456" and _luhn(digits):
                    found = j
            if found is None:
                i += 1
            else:
                yield groups[i][0], groups[found][1]
                i = found + 1


# Earlier kinds win where two overlap.
_DETECTORS: list[tuple[str, Callable[[str], Iterator[Span]]]] = [
    ("EMAIL", _spans_of(EMAIL)), ("CARD", _cards), ("SSN", _spans_of(_SSN)), ("IBAN", _spans_of(_IBAN)),
    ("ADDRESS", _spans_of(_POSTAL, _STREET)), ("PHONE", _spans_of(_PHONE)),
]


def _find(text: str) -> list[tuple[int, int, str]]:
    """Personal data in reading order, never overlapping and never inside a UUID."""
    if not text:
        return []
    taken = [(*m.span(), "") for m in _UUID.finditer(text)]
    for kind, detect in _DETECTORS:
        new = [(a, b, kind) for a, b in detect(text)]
        if new:
            taken = _merge(taken, new)
    return [s for s in taken if s[2]]


def _merge(taken: list, new: list) -> list:
    out: list = []
    for priority, (a, b, kind) in sorted([(0, s) for s in taken] + [(1, s) for s in new], key=lambda x: (x[1][0], x[0])):
        if out and a < out[-1][1]:
            if priority == 1 or out[-1][3] == 0:
                continue
            out.pop()  # an earlier kind takes the place of a later one it overlaps
        out.append((a, b, kind, priority))
    return [s[:3] for s in out]


def find_pii(text: str) -> list[tuple[str, str]]:
    return [(kind, text[a:b]) for a, b, kind in _find(text)]


def _replace(text: str, swap: Callable[[str, str], str]) -> str:
    out, at = [], 0
    for a, b, kind in _find(text):
        out += [text[at:a], swap(kind, text[a:b])]
        at = b
    return "".join([*out, text[at:]])


def redact_cards(value):
    """Remove card numbers from every string in a JSON-like value."""
    return _walk(value, lambda s: _replace(s, lambda kind, v: CARD_REMOVED if kind == "CARD" else v))


# ------------------------------------------------------------------ masking

_ADDRESS_KEYS = {"address", "shipping_address", "billing_address"}
_NAME_KEYS = {"customer_name", "display_name", "full_name"}


def _is_id(key: str | None, value: str) -> bool:
    """Ids look like phone numbers often enough; what a field is called settles it."""
    return key is not None and (key == "id" or key.endswith(("_id", "_ids"))) and "@" not in value


def _walk(value, change: Callable[[str], str], key: str | None = None, *, spare_ids: bool = True):
    if isinstance(value, str):
        return value if spare_ids and _is_id(key, value) else change(value)
    if isinstance(value, (list, tuple)):
        return [_walk(v, change, key, spare_ids=spare_ids) for v in value]
    if isinstance(value, dict):
        return {k: _walk(v, change, k, spare_ids=spare_ids) for k, v in value.items()}
    return value


def _mask(kind: str, value: str) -> str:
    if kind == "EMAIL":
        local, _, domain = value.partition("@")
        return f"{local[:1]}•••@{domain}"
    if kind == "PHONE":
        return "[PHONE •••" + re.sub(r"\D", "", value)[-2:] + "]"
    return f"[{kind}]"


def mask_text(text: str) -> str:
    return _replace(text, _mask) if text else text


def mask_obj(obj, known: Tokenizer | None = None):
    """Mask every string inside a JSON-like value, and values already ``known`` to be personal."""
    def change(s: str) -> str:
        return mask_text(known.swap_known(s, lambda kind, _: f"[{kind}]") if known else s)

    def by_key(value):
        if isinstance(value, dict):
            return {k: f"[{'ADDRESS' if k in _ADDRESS_KEYS else 'NAME'}]"
                    if isinstance(v, str) and v and k in _ADDRESS_KEYS | _NAME_KEYS else by_key(v)
                    for k, v in value.items()}
        return [by_key(v) for v in value] if isinstance(value, (list, tuple)) else value
    return _walk(by_key(obj), change)


# ------------------------------------------------------------------- tokens

_TOKEN = re.compile(r"\[([A-Z]+_\d+)\]")


def without_pii(text: str) -> str:
    """The text with personal data and tokens cut out."""
    return _replace(_TOKEN.sub(" ", text), lambda kind, value: " ")


@dataclass
class Tokenizer:
    """Reversible tokens for personal data sent to a model.

    ``protect`` replaces values with stable tokens such as ``[EMAIL_1]``;
    ``reveal`` swaps them back at the tool boundary. ``know`` registers a
    value no pattern would find, like the customer's name.
    """

    forward: dict[str, str] = field(default_factory=dict)
    backward: dict[str, str] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    known: list[str] = field(default_factory=list)  # values to look for by themselves; patterns find the others

    def know(self, kind: str, value: str | None) -> None:
        if value and len(value) >= 4 and value not in self.known:
            self._token(kind, value)
            self.known.append(value)

    def _token(self, kind: str, value: str) -> str:
        if value not in self.forward:
            self.counts[kind] = self.counts.get(kind, 0) + 1
            self.forward[value] = f"[{kind}_{self.counts[kind]}]"
            self.backward[self.forward[value]] = value
        return self.forward[value]

    def swap_known(self, text: str, swap: Callable[[str, str], str]) -> str:
        if not self.known:
            return text
        known = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(v) for v in sorted(self.known, key=len, reverse=True))
                           + r")(?!\w)")
        return known.sub(lambda m: swap(self.forward[m[0]].strip("[]").rpartition("_")[0], m[0]), text)

    def protect(self, value):
        """Tokenize every string in a JSON-like value. Text that already looks like a token is disarmed."""
        def change(s: str) -> str:
            return _replace(self.swap_known(_TOKEN.sub(r"(\1)", s), self._token), self._token)
        return _walk(value, change)

    def reveal(self, value):
        return _walk(value, lambda s: _TOKEN.sub(lambda m: self.backward.get(m[0], m[0]), s), spare_ids=False)

    def to_state(self) -> dict:
        return {"backward": self.backward, "known": self.known}

    @classmethod
    def from_state(cls, data: dict | None) -> Tokenizer:
        t = cls(known=list((data or {}).get("known", [])))
        for token, original in (data or {}).get("backward", {}).items():
            t.backward[token] = original
            t.forward[original] = token
            kind = token.strip("[]").rpartition("_")[0]
            t.counts[kind] = t.counts.get(kind, 0) + 1
        return t
