"""Pick up work that a stopped process left behind (F2).

A turn holds its conversation's lock for as long as it runs, and the lock
goes with the process. So a turn that is still 'running' while its lock is
free has been abandoned, and any process may finish it.
"""

from __future__ import annotations

import logging
import uuid

from cairn.channels import delivery
from cairn.db.core import fetch_all, tenant_tx
from cairn.db.locks import Busy
from cairn.engine.approvals import run_direct
from cairn.engine.orchestrator import MAX_RESUMES, continue_after_approval, resume_turn
from cairn.jobs.registry import every
from cairn.tools import layer

__all__ = ["MAX_RESUMES", "resume_interrupted"]

log = logging.getLogger("cairn.recovery")
GRACE_SECONDS = 20
IN_FLIGHT_SECONDS = 120  # longer than any call and its retry


@every(15)
async def resume_interrupted(tenant_id: uuid.UUID) -> None:
    async with tenant_tx(tenant_id) as conn:
        turns = await fetch_all(conn, """
            select t.id, t.conversation_id from turns t join conversations c on c.id = t.conversation_id
            where t.status = 'running' and not c.is_test
              and coalesce((select max(k.created_at) from checkpoints k where k.turn_id = t.id), t.started_at)
                  < now() - make_interval(secs => %s)
            order by t.started_at limit 50""", (GRACE_SECONDS,))
        # A reviewer decided, and the process stopped before acting on it.
        decided = await fetch_all(conn, """
            select k.id, k.conversation_id from tool_calls k left join conversations c on c.id = k.conversation_id
            where k.decided_at < now() - make_interval(secs => %s) and not coalesce(c.is_test, false)
              and (k.status = 'approved' or (k.status = 'denied' and c.status = 'awaiting_approval'
                                             and c.state->'pending_approval'->>'call_id' = k.id::text))
              and not exists (select 1 from turns t where t.approval_call_id = k.id)
            limit 50""", (GRACE_SECONDS,))
        # An outside agent's own call has no turn to resume; ask the store how it ended.
        in_flight = await fetch_all(conn, """
            select id from tool_calls where status = 'executing' and conversation_id is null
              and greatest(created_at, coalesce(decided_at, created_at)) < now() - make_interval(secs => %s)
            limit 50""", (IN_FLIGHT_SECONDS,))
    for t in turns:
        await _attempt(resume_turn(tenant_id, t["id"], emit=delivery.live(t["conversation_id"]), wait=0),
                       f"turn {t['id']}")
    for k in decided:
        followed_up = (continue_after_approval(tenant_id, k["id"], emit=delivery.live(k["conversation_id"]))
                       if k["conversation_id"] else run_direct(tenant_id, k["id"]))
        await _attempt(followed_up, f"approval {k['id']}")
    for k in in_flight:
        await _attempt(layer.settle(tenant_id, k["id"]), f"call {k['id']}")


async def _attempt(work, what: str) -> None:
    try:
        await work
        log.info("resumed %s", what)
    except Busy:
        pass  # another process has it
    except Exception:  # noqa: BLE001 - one bad turn must not keep the others waiting
        log.exception("could not resume %s", what)
