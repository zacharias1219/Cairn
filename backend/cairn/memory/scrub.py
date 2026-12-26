"""Finding one person's details in free text, wherever it is stored (F7).

Deleting a customer's own rows is not enough: a test case, a job, an audit
entry or someone else's message can mention them. The columns to look at come
from the database catalog, so a new table is covered the day it is created.

Matching is exact: ``am@corp.com`` is not found in ``sam@corp.com``. Phone
numbers match however they are punctuated.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable

from psycopg import AsyncConnection, sql

from cairn.db.core import fetch_all, fetch_one
from cairn.security.crypto import keyed_hash

ERASED = "[erased]"

# The company's own staff, as users of Cairn. They are not customers here, even with the same address.
STAFF_TABLES = {"users": "sign-in accounts", "tenants": "the company itself"}
STAFF_COLUMNS = ("actor_label", "approver_label", "requested_by")
_OWN_LOG = "erasure_requests"
# The built-in test pack plays invented people. Cases someone saved may hold real ones.
_ONLY = {"eval_cases": "key like 'custom.%%'"}

# Inside JSON a line break is written \n, so the letter before a match can belong to an escape.
_START = r"(?:(?<=\\[nrtbf])|(?<![A-Za-z0-9._%+-]))"
_END = r"(?![A-Za-z0-9-]|\.[A-Za-z0-9])"
_SEPARATOR = r"[\s().-]{0,3}"


def _phone(value: str) -> str | None:
    digits = re.sub(r"\D", "", value)
    if len(digits) < 7:
        return None
    return rf"(?<!\d)(?:\+?\d{{1,3}}{_SEPARATOR})?\(?" + _SEPARATOR.join(digits[-10:]) + r"(?!\d)"


def pattern(customer: dict) -> str | None:
    """A Postgres regular expression for every detail that identifies this customer."""
    found = [_START + re.escape(v.strip()) + _END for v in (customer.get("email"), customer.get("crm_id"))
             if v and len(v.strip()) >= 4]
    if customer.get("phone") and (p := _phone(customer["phone"])):
        found.append(p)
    return "|".join(f"(?:{f})" for f in found) or None


def pseudonym(customer_id: uuid.UUID | str) -> str:
    """Stands in for an erased customer, so the audit log still shows which entries concern one person."""
    return "erased-" + keyed_hash("pseudonym", str(customer_id))[:16]


async def text_columns(conn: AsyncConnection) -> list[dict]:
    """Every tenant column that can hold text: {"t": table, "c": column, "kind": "text" | "jsonb" | "ARRAY"}."""
    return await fetch_all(conn, """
        select c.table_name as t, c.column_name as c,
          case when c.data_type = 'character varying' then 'text' else c.data_type end as kind
        from information_schema.columns c join information_schema.tables b using (table_schema, table_name)
        where c.table_schema='public' and b.table_type='BASE TABLE' and c.is_generated='NEVER'
          and (c.data_type in ('text','character varying','jsonb') or c.udt_name = '_text')
          and c.table_name <> all(%s) and c.column_name <> all(%s) order by 1, 2""",
        ([*STAFF_TABLES, _OWN_LOG, "schema_migrations"], list(STAFF_COLUMNS)))


def mentions(columns: Iterable[dict], table: str) -> str:
    """SQL for "this row mentions %(pat)s"."""
    return " or ".join(f'"{c["c"]}"::text ~* %(pat)s' for c in columns if c["t"] == table) or "false"


async def replace_everywhere(conn: AsyncConnection, columns: list[dict], pat: str, new: str) -> dict[str, int]:
    """Replace every match in the tenant's data. Returns how many values changed, per table."""
    changed: dict[str, int] = {}
    for col in columns:
        c, t = sql.Identifier(col["c"]), sql.Identifier(col["t"])
        swapped = {
            "text": "regexp_replace({c}, %(pat)s, %(new)s, 'gi')",
            "jsonb": "regexp_replace({c}::text, %(pat)s, %(new)s, 'gi')::jsonb",
            "ARRAY": "(select array_agg(regexp_replace(x, %(pat)s, %(new)s, 'gi') order by i) "
                     "from unnest({c}) with ordinality u(x, i))",
        }[col["kind"]]
        only = " and " + _ONLY[col["t"]] if col["t"] in _ONLY else ""
        cur = await conn.execute(
            sql.SQL("update {t} set {c} = " + swapped + " where {c}::text ~* %(pat)s" + only).format(c=c, t=t),
            {"pat": pat, "new": new})
        if cur.rowcount:
            changed[col["t"]] = changed.get(col["t"], 0) + cur.rowcount
    return changed


async def hashes(conn: AsyncConnection, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> list[str]:
    row = await fetch_one(conn, "select email, phone, crm_id from customers where id=%s", (customer_id,))
    return identifier_hashes(tenant_id, row or {})


def identifier_hashes(tenant_id: uuid.UUID | str, customer: dict) -> list[str]:
    """Keyed hashes that recognize a person's record without saying who they are."""
    return [keyed_hash("erasure", f"{tenant_id}:{k}:{customer[k].lower()}")
            for k in ("email", "phone", "crm_id") if customer.get(k)]
