"""What every response and request must satisfy, whichever route handles it."""

from __future__ import annotations

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse

from cairn.channels.email import MAX_RAW_BYTES
from cairn.config import get_settings

MAX_BODY = 2 * 1024 * 1024
_LARGER = {"/v1/email/inbound/": MAX_RAW_BYTES}

# A page that needs more (the demo store) sets its own policy.
STRICT_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; "
              "frame-ancestors 'none'")
_API_DOCS = ("/docs", "/redoc")  # development only; they load their scripts from a CDN


class Edge:
    """ASGI middleware: a cap on request bodies and the security headers on every response."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        limit = next((n for prefix, n in _LARGER.items() if path.startswith(prefix)), MAX_BODY)
        received, too_large, started = 0, False, False

        async def capped_receive():
            nonlocal received, too_large
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                too_large = True
                return {"type": "http.disconnect"}  # stop reading; the 413 below is what the caller sees
            return message

        async def safe_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                if too_large:
                    message = {**message, "status": 413}
                h = MutableHeaders(scope=message)
                h.setdefault("x-content-type-options", "nosniff")
                h.setdefault("referrer-policy", "strict-origin-when-cross-origin")
                if not path.startswith(_API_DOCS):
                    h.setdefault("content-security-policy", STRICT_CSP)
                if path.startswith("/api/"):
                    h.setdefault("cache-control", "no-store")
                if get_settings().env == "production":
                    h.setdefault("strict-transport-security", "max-age=31536000")
            await send(message)

        try:
            declared = int(Headers(scope=scope).get("content-length", 0))
        except ValueError:
            declared = 0
        refuse = JSONResponse({"detail": "request is too large"}, 413)
        try:
            await (refuse if declared > limit else self.app)(scope, capped_receive, safe_send)
        except Exception:
            if not too_large or started:
                raise
            await refuse(scope, receive, safe_send)
