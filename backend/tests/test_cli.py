"""Setting up a real company from the command line."""

import secrets
import subprocess
import sys

from cairn.db.core import fetch_one, system_tx
from cairn.outcomes.billing import terms

from .helpers import one
from .test_access import PASSWORD, http, sign_in


def cairn(*args: str, stdin: str = "") -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "cairn.cli", *args], input=stdin, capture_output=True, text=True,
                          timeout=50)


async def test_create_a_company_and_its_first_admin(database):
    slug = f"northwind-{secrets.token_hex(3)}"
    r = cairn("tenant", "create", "Northwind Tea", "--slug", slug)
    assert r.returncode == 0, r.stderr
    assert "widget key" in r.stdout and "pk_" in r.stdout
    email = f"ana@{slug}.example"
    r = cairn("user", "add", email, "--tenant", slug, "--name", "Ana", "--role", "admin", stdin=PASSWORD + "\n")
    assert r.returncode == 0, r.stderr
    assert PASSWORD not in r.stdout + r.stderr
    async with http() as c:
        assert (await sign_in(c, email)).json()["role"] == "admin"
        me = (await c.get("/api/auth/me")).json()
        assert me["tenant"]["name"] == "Northwind Tea"
        assert not (await one(me["tenant"]["id"], "select is_demo from tenants"))["is_demo"]
    for args, stdin, why in [
        (("tenant", "create", "Again", "--slug", slug), "", "already"),
        (("tenant", "create", "Bad", "--slug", "No Spaces"), "", "slug"),
        (("user", "add", email, "--tenant", slug, "--name", "Ana", "--role", "viewer"), PASSWORD + "\n", "already"),
        (("user", "add", "b@x.example", "--tenant", slug, "--name", "B", "--role", "viewer"), "short\n", "12"),
        (("user", "add", "b@x.example", "--tenant", "nobody-here", "--name", "B", "--role", "viewer"), PASSWORD + "\n",
         "not found"),
    ]:
        r = cairn(*args, stdin=stdin)
        assert r.returncode != 0 and why in r.stderr, (args, r.stderr)
        assert "Traceback" not in r.stderr


async def test_an_operator_sets_a_negotiated_price(database):
    slug = f"scale-{secrets.token_hex(3)}"
    assert cairn("tenant", "create", "Big Tea", "--slug", slug).returncode == 0
    assert "Scale" in cairn("tenant", "plan", slug, "--plan", "growth", "--rate", "0.5").stderr
    r = cairn("tenant", "plan", slug, "--plan", "scale", "--rate", "0.80", "--fee", "5000")
    assert r.returncode == 0, r.stderr
    async with system_tx() as conn:
        t = await fetch_one(conn, "select plan, settings from tenants where slug=%s", (slug,))
    pays = terms(t)
    assert (pays.plan, str(pays.rate), str(pays.fee)) == ("scale", "0.8", "5000.0")
