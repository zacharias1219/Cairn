"""Regular expressions people write in rules, kept to a predictable cost.

Python's matcher backtracks, so a small pattern can take minutes on the
wrong text. ``check`` reads the parsed pattern and counts how many ways it
could match from one starting point; a pattern with too many is refused when
the rule is saved. ``search`` then looks at the text in short overlapping
windows, so the work grows with the text and not with its square.
"""

from __future__ import annotations

import re
from functools import lru_cache
from re import _compiler, _constants, _parser  # the parse tree has no public name

MAX_LENGTH = 500
MAX_WAYS = 2500
WINDOW = 1000  # a match up to half this long is always found, wherever it starts
_ENDLESS = float("inf")
_CHARS = [chr(c) for c in range(256)] + ["\u2003", "\u2019", "\u0416", "\u4e2d"]  # enough to tell classes apart

_c = _constants
_REPEATS = (_c.MAX_REPEAT, _c.MIN_REPEAT, _c.POSSESSIVE_REPEAT)
_LOOKS = (_c.ASSERT, _c.ASSERT_NOT)


class PatternError(ValueError):
    pass


def _first(seq) -> tuple[frozenset[str], bool]:
    """Characters a match of ``seq`` can start with, and whether it can match nothing."""
    chars: frozenset[str] = frozenset()
    for i, (op, av) in enumerate(seq):
        if op is _c.AT or op in _LOOKS:
            continue
        if op is _c.SUBPATTERN:
            got, empty = _first(av[-1])
        elif op is _c.ATOMIC_GROUP:
            got, empty = _first(av)
        elif op is _c.BRANCH:
            parts = [_first(b) for b in av[1]]
            got, empty = frozenset().union(*(p[0] for p in parts)), any(p[1] for p in parts)
        elif op in _REPEATS:
            got, empty = _first(av[2])
            empty = empty or av[0] == 0
        elif op in (_c.GROUPREF, _c.GROUPREF_EXISTS):
            raise PatternError("a pattern cannot refer back to an earlier group")
        else:
            one = _compiler.compile(seq[i:i + 1], re.I)
            got, empty = frozenset(c for c in _CHARS if one.fullmatch(c)), False
        chars |= got
        if not empty:
            return chars, False
    return chars, True


def _ways(seq, follow: frozenset[str]) -> float:
    """How many ways ``seq`` can match from one place, when ``follow`` can come after it."""
    total: float = 1
    for i in range(len(seq) - 1, -1, -1):
        op, av = seq[i]
        if op is _c.SUBPATTERN:
            total *= _ways(av[-1], follow)
        elif op is _c.ATOMIC_GROUP:
            total *= _ways(av, follow)
        elif op in _LOOKS:
            total *= _ways(av[1], frozenset())
        elif op is _c.BRANCH:
            ways = [_ways(b, follow) for b in av[1]]
            firsts = [_first(b) for b in av[1]]
            distinct = sum(len(f) for f, _ in firsts) == len(frozenset().union(*(f for f, _ in firsts)))
            total *= max(ways) if distinct and not any(e for _, e in firsts) else sum(ways)
        elif op in _REPEATS:
            low, high, sub = av[0], min(av[1], WINDOW), av[2]
            start, empty = _first(sub)
            inner = _ways(sub, start | follow)
            if empty or inner > 1:
                total *= inner ** high if high <= 10 else _ENDLESS
            if start & follow and op is not _c.POSSESSIVE_REPEAT:
                total *= max(high - low, 0) + 1
        got, empty = _first(seq[i:i + 1])
        if op is not _c.AT and op not in _LOOKS:
            follow = got | follow if empty else got
    return total


@lru_cache(maxsize=512)
def check(pattern: str) -> tuple[re.Pattern[str], bool]:
    """The compiled pattern and whether it asks for the end of the text. Raises PatternError saying what to change."""
    if not isinstance(pattern, str):
        raise PatternError("a pattern must be text")
    if len(pattern) > MAX_LENGTH:
        raise PatternError(f"a pattern can be at most {MAX_LENGTH} characters long")
    try:
        tree = _parser.parse(pattern, re.I)
        ways = _ways(tree, frozenset())
        compiled = re.compile(pattern, re.I)
    except (re.error, RecursionError, OverflowError) as e:
        raise PatternError(f"the pattern is not a valid regular expression: {e}") from e
    if ways > MAX_WAYS:
        raise PatternError("the pattern could take too long on some texts. Use at most one open-ended part such as "
                           "'.*', give the others a limit such as '.{0,40}', and do not repeat a repeated group")
    return compiled, "AT_END" in repr(tree.data)


def search(pattern: str, text: str) -> bool:
    compiled, ends = check(pattern)
    for start in range(0, max(len(text) - WINDOW // 2, 1), WINDOW // 2):
        stop = min(start + WINDOW, len(text))
        m = compiled.search(text, start, stop)
        if m is None:
            continue
        if m.end() < stop or stop == len(text):
            return True
        # The match touches the window's edge, which is not the end of the text: look again with more of it.
        if not ends and compiled.match(text, m.start(), m.start() + WINDOW):
            return True
    return False
