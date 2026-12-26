"""The Cairn API: one Python service (section 9)."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from fastapi import FastAPI, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from cairn.api.edge import Edge
from cairn.api.routes import console, pap, public
from cairn.config import get_settings
from cairn.db import migrate
from cairn.db.core import close_pools, open_pools
from cairn.memory import erasure_log

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("cairn.api")


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    await open_pools(max_size=20)
    stop = asyncio.Event()
    worker = None
    if s.run_worker:
        from cairn.jobs.worker import run_forever

        worker = asyncio.create_task(run_forever(stop))
    try:
        yield
    finally:
        stop.set()
        if worker:
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await worker
        await close_pools()


_docs = {"docs_url": None, "redoc_url": None, "openapi_url": None} if get_settings().env == "production" else {}
app = FastAPI(title="Cairn", version="0.1.0", lifespan=lifespan, **_docs,
              description="The supervised, auditable front door for a business. Every agent leaves a trail.")

_origins = [o.strip() for o in get_settings().cors_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins if _origins != ["*"] else ["*"],
    allow_credentials=_origins != ["*"],
    allow_methods=["*"], allow_headers=["*"],
)


class ErasuresFirst:
    """After a restore nobody is served until the erasures made since that backup are repeated (section 10)."""

    def __init__(self, inner) -> None:
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and scope["path"] not in ("/healthz", "/readyz"):
            try:
                why = await erasure_log.problem()
            except Exception:  # noqa: BLE001 - not knowing is reason enough to wait
                log.exception("the erasure log could not be checked")
                why = "not ready"
            if why:
                if scope["type"] == "websocket":
                    return await WebSocket(scope, receive, send).close(code=1013)
                return await JSONResponse({"detail": "The service is starting up. Please try again shortly."}, 503,
                                          {"retry-after": "60"})(scope, receive, send)
        await self.inner(scope, receive, send)


app.add_middleware(ErasuresFirst)
app.add_middleware(Edge)  # added last, so it wraps everything above

app.include_router(console.router)
app.include_router(public.router)
app.include_router(pap.router)


@app.get("/healthz")
async def healthz():
    """Liveness: the process answers. Restart it when this fails."""
    return {"ok": True, "model_mode": "claude" if get_settings().use_claude else "sandbox"}


@app.get("/readyz")
async def readyz():
    """Readiness: the database answers and its schema matches this build. Send no traffic until it does."""
    try:
        async with asyncio.timeout(3):
            missing = await migrate.pending()
            erasures = None if missing else await erasure_log.problem()
    except Exception:  # noqa: BLE001 - whatever the reason, we are not ready
        log.exception("readiness check failed")
        return JSONResponse({"ready": False, "problem": "the database is not reachable"}, 503)
    if missing:
        return JSONResponse({"ready": False, "problem": f"{len(missing)} migrations are not applied"}, 503)
    if erasures:
        return JSONResponse({"ready": False, "problem": erasures}, 503)
    return {"ready": True}
