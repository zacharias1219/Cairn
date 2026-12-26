"""Operator console API (F11): one module per console area."""

from fastapi import APIRouter

from cairn.api.routes.console import (
    approvals,
    audit,
    auth,
    config,
    conversations,
    customers,
    evals,
    knowledge,
    monitoring,
    outcomes,
    overview,
    pap_admin,
    playground,
    rules,
    settings,
    tools,
)

router = APIRouter(prefix="/api")
for _m in (auth, overview, conversations, audit, approvals, playground, config, rules, tools, knowledge, evals, customers, outcomes, monitoring, pap_admin, settings):
    router.include_router(_m.router)
