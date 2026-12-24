"""How a tool call reaches the system behind it.

The tool layer decides *whether* a call runs (schemas, rules, approvals,
idempotency). A transport only carries it. Which one a turn gets is decided
once, by ``choose``: a test conversation can never reach a live system.
"""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING, Protocol

import httpx

from cairn.security.crypto import unseal
from cairn.tools import sandbox_commerce

if TYPE_CHECKING:
    from cairn.tools.layer import ToolSpec


class Transport(Protocol):
    async def call(self, spec: ToolSpec, args: dict, key: str, tenant_id: uuid.UUID) -> tuple[dict, bool]:
        """Run the call. Returns (output, is_error); raises when the outcome is unknown."""


def _request(spec: ToolSpec, args: dict, key: str) -> dict:
    return {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "tools/call",
            "params": {"name": spec.name, "arguments": args, "_meta": {"idempotency_key": key}}}


def _unwrap(resp: dict) -> tuple[dict, bool]:
    if "error" in resp:
        raise RuntimeError(resp["error"].get("message", "MCP error"))
    result = resp["result"]
    out = result.get("structuredContent")
    if out is None:
        text = "".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
        out = json.loads(text) if text.strip().startswith("{") else {"text": text}
    return out, bool(result.get("isError"))


class Sandbox:
    """The in-process mock commerce server (demos, playground, evals)."""

    async def call(self, spec, args, key, tenant_id):
        return _unwrap(sandbox_commerce.current.get().handle(_request(spec, args, key)))


class McpHttp:
    """A tenant's own MCP server, with that tenant's sealed credential."""

    async def call(self, spec, args, key, tenant_id):
        headers = {"content-type": "application/json", "accept": "application/json", "idempotency-key": key}
        if spec.credential:
            headers["authorization"] = f"Bearer {unseal(*spec.credential, tenant_id).decode()}"
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(spec.server_url, json=_request(spec, args, key), headers=headers)
            r.raise_for_status()
            return _unwrap(r.json())


def choose(spec: ToolSpec, *, is_test: bool) -> Transport:
    if is_test or spec.server_url == sandbox_commerce.SANDBOX_URL:
        return Sandbox()
    return McpHttp()
