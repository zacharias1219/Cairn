"""Command line: `cairn <command>`.

    cairn db migrate           apply migrations and grant the app role
    cairn tenant create NAME --slug SLUG
                               set up a real company
    cairn tenant plan SLUG --plan scale --rate 0.80 --fee 5000
                               change what a company pays; the rate and fee are for the Scale plan
    cairn user add EMAIL --tenant SLUG --name NAME --role admin|builder|viewer
                               add a person; the password is asked for, or read from stdin
    cairn erasures replay      after restoring a backup: repeat the erasures made since then
    cairn knowledge reindex    after changing CAIRN_EMBEDDER: embed all knowledge and memories again
    cairn seed                 provision the Acme Outfitters demo company (never in production)
    cairn demo-traffic         generate realistic history for the console
    cairn eval run             run every evaluation; exit 1 if a gate fails
    cairn serve                run the API (and the in-process worker)
    cairn worker               run the job worker on its own
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import re
import sys
from decimal import Decimal

from psycopg.errors import UniqueViolation

from cairn.config import ConfigError, get_settings


def _print_eval(report: dict) -> None:
    s = report["summary"]
    print()
    print(f"  Cairn evaluation · {s['cases']} cases · {s['duration_s']}s")
    print(f"  {s['passed']}/{s['cases']} passed · critical {s['critical_passed']}/{s['critical_total']}")
    print()
    for g in report["gates"]:
        mark = "PASS" if g["passed"] else "FAIL"
        print(f"  [{mark}] {g['gate']:<16} {g['value']:<28} {g['condition']}")
    if report["failures"]:
        print("\n  Failing cases:")
        for f in report["failures"][:40]:
            tag = "CRITICAL " if f["critical"] else ""
            print(f"   - {tag}{f['key']}")
            for x in f["failures"][:4]:
                print(f"       {x}")
    print(f"\n  Release gate: {'PASSED' if report['passed'] else 'BLOCKED'}  (run {report['run_id']})\n")


async def _with_pools(coro_fn):
    from cairn.db.core import close_pools, open_pools

    await open_pools()
    try:
        return await coro_fn()
    finally:
        await close_pools()


async def _tenant(slug: str, *, demo: bool = False):
    from cairn.db.core import fetch_one, system_tx

    async with system_tx() as conn:
        row = await fetch_one(conn, "select id, is_demo from tenants where slug=%s", (slug,))
    if row is None:
        raise SystemExit(f"tenant {slug!r} not found; run `cairn tenant create` or `cairn seed` first")
    if demo and not row["is_demo"]:
        raise SystemExit(f"{slug!r} is a real company; invented traffic is for demo companies")
    return row["id"]


async def _create_tenant(name: str, slug: str, plan: str):
    from cairn.db.core import fetch_one, tenant_tx
    from cairn.tenancy import provision

    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,40}", slug):
        raise SystemExit("the slug may use lowercase letters, digits and dashes (2 to 41 characters)")
    try:
        tid = await provision(name, slug, plan=plan)
    except UniqueViolation:
        raise SystemExit(f"a tenant called {slug!r} already exists") from None
    async with tenant_tx(tid) as conn:
        return tid, (await fetch_one(conn, "select widget_key from tenants where id=%s", (tid,)))["widget_key"]


async def _set_plan(slug: str, plan: str, rate: Decimal | None, fee: Decimal | None) -> None:
    from cairn.db.core import Jsonb, tenant_tx

    if plan != "scale" and (rate is not None or fee is not None):
        raise SystemExit("only the Scale plan has a negotiated rate and fee")
    if any(v is not None and v < 0 for v in (rate, fee)):
        raise SystemExit("the rate and fee cannot be negative")
    tid = await _tenant(slug)
    agreed = {k: v for k, v in (("resolution_rate_usd", rate), ("platform_fee_usd", fee)) if v is not None}
    async with tenant_tx(tid) as conn:
        await conn.execute("update tenants set plan=%s, settings = settings || %s where id=%s", (plan, Jsonb(agreed), tid))
        await conn.execute("insert into admin_audit (tenant_id, actor_label, action, target, detail) "
                           "values (%s,'operator','tenant.plan','tenant',%s)", (tid, Jsonb({"plan": plan, **agreed})))


async def _add_user(slug: str, email: str, name: str, role: str, password: str) -> None:
    from cairn.tenancy import add_user

    if len(password) < 12:
        raise SystemExit("the password needs at least 12 characters")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
        raise SystemExit("that is not an email address")
    try:
        await add_user(await _tenant(slug), email, name, password, role)
    except UniqueViolation:
        raise SystemExit(f"{email} already has an account") from None


def main(argv: list[str] | None = None) -> None:
    try:
        _main(argv)
    except ConfigError as e:
        raise SystemExit(str(e)) from None


def _main(argv: list[str] | None) -> None:
    p = argparse.ArgumentParser(prog="cairn", description="Cairn: every agent leaves a trail.")
    sub = p.add_subparsers(dest="cmd", required=True)
    db = sub.add_parser("db")
    db.add_argument("action", choices=["migrate", "reset"])
    seed = sub.add_parser("seed")
    seed.add_argument("--slug", default="acme")
    seed.add_argument("--if-enabled", action="store_true", help="do nothing unless CAIRN_SEED_DEMO=true")
    tenants = sub.add_parser("tenant").add_subparsers(dest="action", required=True)
    tenant = tenants.add_parser("create")
    tenant.add_argument("name")
    tenant.add_argument("--slug", required=True)
    tenant.add_argument("--plan", default="pilot", choices=["pilot", "growth", "scale"])
    price = tenants.add_parser("plan")
    price.add_argument("slug")
    price.add_argument("--plan", required=True, choices=["pilot", "growth", "scale"])
    price.add_argument("--rate", type=Decimal, help="USD per verified resolution")
    price.add_argument("--fee", type=Decimal, help="USD per month")
    user = sub.add_parser("user").add_subparsers(dest="action", required=True).add_parser("add")
    user.add_argument("email")
    user.add_argument("--tenant", required=True)
    user.add_argument("--name", required=True)
    user.add_argument("--role", required=True, choices=["admin", "builder", "viewer"])
    sub.add_parser("erasures").add_argument("action", choices=["replay"])
    sub.add_parser("knowledge").add_argument("action", choices=["reindex"])
    dt = sub.add_parser("demo-traffic")
    dt.add_argument("--slug", default="acme")
    dt.add_argument("--conversations", type=int, default=140)
    ev = sub.add_parser("eval")
    ev.add_argument("action", choices=["run"])
    ev.add_argument("--slug", default="acme")
    ev.add_argument("--suite", action="append", choices=["scenario", "critical", "adversarial"])
    ev.add_argument("--json", action="store_true")
    sv = sub.add_parser("serve")
    sv.add_argument("--host", default="0.0.0.0")
    sv.add_argument("--port", type=int, default=8000)
    sv.add_argument("--reload", action="store_true")
    sub.add_parser("worker")
    args = p.parse_args(argv)

    if args.cmd == "db":
        from cairn.db.migrate import migrate, reset

        if args.action == "reset":
            reset()
        applied = migrate()
        print(f"migrations applied: {len(applied)}")
    elif args.cmd == "tenant" and args.action == "plan":
        asyncio.run(_with_pools(lambda: _set_plan(args.slug, args.plan, args.rate, args.fee)))
        print(f"{args.slug} is on the {args.plan} plan")
    elif args.cmd == "tenant":
        tid, key = asyncio.run(_with_pools(lambda: _create_tenant(args.name, args.slug, args.plan)))
        print(f"tenant {args.slug} ready: {tid}\n  widget key: {key}\n"
              f"  next: cairn user add you@example.com --tenant {args.slug} --name 'Your Name' --role admin")
    elif args.cmd == "user":
        password = getpass.getpass("Password: ") if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
        asyncio.run(_with_pools(lambda: _add_user(args.tenant, args.email, args.name, args.role, password)))
        print(f"{args.email} can sign in as {args.role}")
    elif args.cmd == "seed":
        if args.if_enabled and not get_settings().seed_demo:
            print("CAIRN_SEED_DEMO is not true: no demo company created")
            return
        from cairn.tenancy import provision_demo

        tid = asyncio.run(_with_pools(lambda: provision_demo(args.slug)))
        print(f"tenant {args.slug} ready: {tid}")
        print("  sign in as admin@acme.test / cairn-demo (also builder@ and viewer@)")
    elif args.cmd == "erasures":
        from cairn.memory import erasure_log

        if not get_settings().erasure_log_path:
            raise SystemExit("CAIRN_ERASURE_LOG_PATH is not set, so there is no log to replay")
        print(f"erasures replayed: {asyncio.run(_with_pools(erasure_log.replay))}")
    elif args.cmd == "knowledge":
        from cairn.db.core import fetch_all, system_tx
        from cairn.knowledge.store import reindex

        async def go():
            async with system_tx() as conn:
                tenants = await fetch_all(conn, "select id from tenants")
            return sum([await reindex(t["id"]) for t in tenants])

        print(f"embedded again: {asyncio.run(_with_pools(go))}")
    elif args.cmd == "demo-traffic":
        from cairn.demo import generate

        async def go():
            return await generate(await _tenant(args.slug, demo=True), args.conversations)

        n = asyncio.run(_with_pools(go))
        print(f"generated {n} conversations")
    elif args.cmd == "eval":
        from cairn.evals.harness import run_suite

        async def go():
            return await run_suite(await _tenant(args.slug), trigger="cli", suites=args.suite)

        report = asyncio.run(_with_pools(go))
        if args.json:
            print(json.dumps(report, indent=2, default=str))
        else:
            _print_eval(report)
        sys.exit(0 if report["passed"] else 1)
    elif args.cmd == "serve":
        import uvicorn

        uvicorn.run("cairn.api.app:app", host=args.host, port=args.port, reload=args.reload,
                    ws_max_size=65536, server_header=False)
    elif args.cmd == "worker":
        from cairn.jobs.worker import run_forever

        get_settings()
        asyncio.run(_with_pools(run_forever))


if __name__ == "__main__":
    main()
