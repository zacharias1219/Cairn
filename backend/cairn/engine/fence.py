"""Prompt sections that their own content cannot close or imitate.

Content is written as JSON with ``<``, ``>`` and ``&`` escaped, so whatever a
customer, a document or a tool puts in it stays inside its tag.
"""

from __future__ import annotations

import json
from typing import Any

from cairn.db.core import _default

_ESCAPES = str.maketrans({"<": "\\u003c", ">": "\\u003e", "&": "\\u0026"})


def section(tag: str, content: Any, **attrs: str) -> str:
    head = "".join(f' {k}="{v}"' for k, v in attrs.items())
    return f"<{tag}{head}>{json.dumps(content, ensure_ascii=False, default=_default).translate(_ESCAPES)}</{tag}>"


def untrusted(kind: str, content: Any) -> str:
    """Anything a customer, an outside agent, a document or a tool wrote."""
    return section("untrusted", content, kind=kind)
