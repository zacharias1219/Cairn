"""One person, one customer record, whichever channel they use (F7).

The company chooses which details identify a person and which count most
(``settings.identity_keys``, strongest first). Two records describe the same
person when the strongest detail they both have is equal: a shared phone does
not make two email addresses one person.

Only a verified message changes a record. It fills in missing details, takes
over a detail that another person's record still held, and merges records it
proves to be one person. An unverified one just finds the likeliest record.
"""

from __future__ import annotations

import re
import uuid

from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation

from cairn.channels.message import CustomerRef
from cairn.db.core import Jsonb, fetch_all, fetch_one

IDENTITY_KEYS = ("crm_id", "email", "phone")  # the default order; also the only column names used below


async def _keys(conn: AsyncConnection, tenant_id: uuid.UUID, ref: CustomerRef) -> dict[str, str]:
    """The identifying details in this message that the company uses, strongest first."""
    t = await fetch_one(conn, "select settings->'identity_keys' as keys from tenants where id=%s", (tenant_id,))
    given = ref.keys()
    if "email" in given:
        given["email"] = given["email"].strip().lower()
    if "phone" in given:
        given["phone"] = re.sub(r"[^\d+]", "", given["phone"])
    return {k: given[k] for k in t["keys"] or IDENTITY_KEYS if k in IDENTITY_KEYS and given.get(k)}


def _rank(row: dict, keys: dict[str, str]) -> int | None:
    """How strong the link is (0 is strongest), or None when the record is someone else's."""
    for i, (k, v) in enumerate(keys.items()):
        if row[k]:
            return i if row[k] == v else None
    return None


async def resolve_customer(conn: AsyncConnection, tenant_id: uuid.UUID, ref: CustomerRef | None,
                           *, verified: bool | None = None) -> uuid.UUID | None:
    """The customer this message is from, creating the record on first contact."""
    keys = await _keys(conn, tenant_id, ref) if ref else {}
    if not keys:
        return None
    verified = ref.verified if verified is None else verified
    for _ in range(5):
        # Two first contacts can race (a chat and an email at once). The loser looks again and finds the winner.
        try:
            async with conn.transaction():
                found = await _resolve(conn, tenant_id, keys, ref.name, verified)
        except UniqueViolation:
            continue
        if found:
            return found
    raise RuntimeError("could not settle on a customer record")


async def _resolve(conn, tenant_id, keys: dict[str, str], name: str | None, verified: bool) -> uuid.UUID | None:
    where = " or ".join(f"{k} = %({k})s" for k in keys)
    rows = await fetch_all(conn, f"select * from customers where {where} order by id for update", keys)
    ranked = [(rank, r["created_at"], r) for r in rows if (rank := _rank(r, keys)) is not None]
    mine = [r for _, _, r in sorted(ranked, key=lambda x: x[:2])]
    others = [r for r in rows if r not in mine]
    if verified:
        for o in others:  # proven to be this person's now, so it no longer identifies the other one
            taken = [k for k, v in keys.items() if o[k] == v]
            await conn.execute(f"update customers set {', '.join(f'{k}=null' for k in taken)} where id=%s", (o["id"],))
    else:
        keys = {k: v for k, v in keys.items() if not any(o[k] == v for o in others)}
    if not mine:
        cols = list(keys)
        row = await fetch_one(conn, f"""
            insert into customers (tenant_id, display_name, {', '.join(cols)})
            values (%s, %s{', %s' * len(cols)}) on conflict do nothing returning id""",
            (tenant_id, name, *(keys[c] for c in cols)))
        return row and row["id"]
    keep = mine[0]
    await conn.execute("update customers set last_seen_at=now(), display_name=coalesce(display_name, %s) where id=%s",
                       (name, keep["id"]))
    if verified:
        for dup in mine[1:]:
            await _merge(conn, tenant_id, keep["id"], dup, sorted(keys))
        await conn.execute(f"update customers set {', '.join(f'{k}=%({k})s' for k in keys)} where id=%(id)s",
                           {**keys, "id": keep["id"]})
    return keep["id"]


async def _merge(conn: AsyncConnection, tenant_id: uuid.UUID, keep: uuid.UUID, dup: dict, proven_by: list[str]) -> None:
    """Move everything ``dup`` has to ``keep`` and remove it.

    The erasure registry lists every table that can hold a customer's rows, so
    erasing the merged person later still finds all of them.
    """
    from cairn.memory.store import ERASURE_REGISTRY  # imported here: memory pulls in the engine

    tables = await fetch_all(conn, "select table_name as t from information_schema.columns where table_schema='public' "
                                   "and column_name='customer_id' and table_name = any(%s) order by 1",
                             ([t for t in ERASURE_REGISTRY if t != "customers"],))
    await conn.execute("select set_config('cairn.merge', 'on', true)")  # lets the trail change owner, nothing else
    moved = {}
    for t in (r["t"] for r in tables):
        cur = await conn.execute(f"update {t} set customer_id=%s where customer_id=%s", (keep, dup["id"]))
        if cur.rowcount:
            moved[t] = cur.rowcount
    # Paused turns carry the id in their saved state.
    await conn.execute("update checkpoints set state=jsonb_set(state, '{customer_id}', to_jsonb(%s::text)) "
                       "where customer_id=%s and state->>'customer_id' = %s", (str(keep), keep, str(dup["id"])))
    await conn.execute("select set_config('cairn.merge', 'off', true)")
    await conn.execute("delete from customers where id=%s", (dup["id"],))
    await conn.execute("""
        update customers set display_name=coalesce(display_name, %(name)s), attributes=%(attributes)s || attributes,
          memory_consent=memory_consent and %(consent)s, created_at=least(created_at, %(created)s),
          crm_id=coalesce(crm_id, %(crm)s), email=coalesce(email, %(email)s), phone=coalesce(phone, %(phone)s)
        where id=%(id)s""",
        {"id": keep, "name": dup["display_name"], "attributes": Jsonb(dup["attributes"]),
         "consent": dup["memory_consent"], "created": dup["created_at"], "crm": dup["crm_id"], "email": dup["email"],
         "phone": dup["phone"]})
    await conn.execute("insert into admin_audit (tenant_id, actor_label, action, target, detail) "
                       "values (%s,'identity resolution','customer.merge',%s,%s)",
                       (tenant_id, f"customer:{keep}", Jsonb({"proven_by": proven_by, "moved": moved})))
