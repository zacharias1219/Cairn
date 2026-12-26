"""Knowledge sources, chunking and hybrid retrieval (F6)."""

from __future__ import annotations

import difflib
import re
import uuid
from dataclasses import dataclass

from psycopg import AsyncConnection

from cairn.db.core import fetch_all, fetch_one, tenant_tx, vec
from cairn.knowledge.embed import embed, tokens
from cairn.security.pii import without_pii

MAX_CHUNK_CHARS = 700


def chunk(content: str) -> list[tuple[str | None, str]]:
    """Split on markdown headings, then pack paragraphs up to a size."""
    sections: list[tuple[str | None, list[str]]] = [(None, [])]
    for line in content.splitlines():
        m = re.match(r"^#{1,4}\s+(.*)", line)
        if m:
            sections.append((m.group(1).strip(), []))
        else:
            sections[-1][1].append(line)
    out: list[tuple[str | None, str]] = []
    for heading, lines in sections:
        paras = [p.strip() for p in "\n".join(lines).split("\n\n") if p.strip()]
        buf = ""
        for p in paras:
            if buf and len(buf) + len(p) > MAX_CHUNK_CHARS:
                out.append((heading, buf))
                buf = p
            else:
                buf = f"{buf}\n\n{p}" if buf else p
        if buf:
            out.append((heading, buf))
    return out


def _indexed(title: str, heading: str | None, text: str) -> str:
    return f"{title} {heading or ''} {text}"


async def reindex(tenant_id: uuid.UUID) -> int:
    """Embed every chunk and memory again, after the embedder changed."""
    n = 0
    async with tenant_tx(tenant_id) as conn:
        for c in await fetch_all(conn, "select c.id, c.heading, c.content, s.title from knowledge_chunks c "
                                       "join knowledge_sources s on s.id = c.source_id"):
            await conn.execute("update knowledge_chunks set embedding=%s::vector where id=%s",
                               (vec(await embed(_indexed(c["title"], c["heading"], c["content"]))), c["id"]))
            n += 1
        for m in await fetch_all(conn, "select id, content from memory_items"):
            await conn.execute("update memory_items set embedding=%s::vector where id=%s",
                               (vec(await embed(without_pii(m["content"]))), m["id"]))
            n += 1
    return n


async def upsert_source(
    conn: AsyncConnection, tenant_id: uuid.UUID, *, title: str, content: str, owner: str,
    kind: str = "policy", url: str | None = None, source_id: uuid.UUID | None = None,
    review_interval_days: int = 90, reviewed_at=None, by: str | None = None, note: str | None = None,
) -> dict | None:
    """Create a source, or change one, and keep the text it had. None when the source does not exist."""
    if source_id:
        row = await fetch_one(conn, """
            update knowledge_sources set title=%s, content=%s, owner=%s, kind=%s, url=%s,
              review_interval_days=%s, updated_at=now(), version=version + 1, reviewed_at=coalesce(%s, now())
            where id=%s returning *""",
            (title, content, owner, kind, url, review_interval_days, reviewed_at, source_id))
        if row is None:
            return None
        await conn.execute("delete from knowledge_chunks where source_id=%s", (source_id,))
    else:
        row = await fetch_one(conn, """
            insert into knowledge_sources (tenant_id, title, content, owner, kind, url,
              review_interval_days, reviewed_at)
            values (%s,%s,%s,%s,%s,%s,%s,coalesce(%s, now())) returning *""",
            (tenant_id, title, content, owner, kind, url, review_interval_days, reviewed_at))
    await conn.execute("""
        insert into knowledge_versions (tenant_id, source_id, version, title, content, owner, kind, url,
          review_interval_days, reviewed_at, actor_label, note)
        select tenant_id, id, version, title, content, owner, kind, url, review_interval_days, reviewed_at, %s, %s
        from knowledge_sources where id=%s""", (by, note, row["id"]))
    for i, (heading, text) in enumerate(chunk(content)):
        await conn.execute(
            "insert into knowledge_chunks (tenant_id, source_id, ord, heading, content, embedding) "
            "values (%s,%s,%s,%s,%s,%s::vector)",
            (tenant_id, row["id"], i, heading, text, vec(await embed(_indexed(title, heading, text)))),
        )
    return row


async def versions(conn: AsyncConnection, source_id: uuid.UUID) -> list[dict]:
    return await fetch_all(conn, "select version, title, owner, actor_label as changed_by, note, created_at "
                                 "from knowledge_versions where source_id=%s order by version desc", (source_id,))


async def version(conn: AsyncConnection, source_id: uuid.UUID, number: int) -> dict | None:
    """One version, with what it changed compared to the one before."""
    rows = await fetch_all(conn, """
        select version, title, content, owner, kind, url, review_interval_days, reviewed_at, actor_label as changed_by,
          note, created_at
        from knowledge_versions where source_id=%s and version in (%s, %s) order by version desc""",
        (source_id, number, number - 1))
    if not rows or rows[0]["version"] != number:
        return None
    before, after = ([f"{k}: {r[k]}" for k in ("title", "owner", "kind", "url", "review_interval_days")]
                     + ["", *r["content"].splitlines()] if r else [] for r in (rows[1] if rows[1:] else None, rows[0]))
    return {**rows[0], "diff": "\n".join(difflib.unified_diff(
        before, after, f"version {number - 1}", f"version {number}", lineterm=""))}


async def rollback(conn: AsyncConnection, tenant_id: uuid.UUID, source_id: uuid.UUID, number: int, by: str) -> dict | None:
    """Publish an earlier text again, with the review date it had, as a new version."""
    old = await version(conn, source_id, number)
    if old is None:
        return None
    fields = ("title", "content", "owner", "kind", "url", "review_interval_days", "reviewed_at")
    return await upsert_source(conn, tenant_id, source_id=source_id, by=by, note=f"Back to version {number}",
                               **{k: old[k] for k in fields})


@dataclass
class Hit:
    chunk_id: str
    source_id: str
    title: str
    heading: str | None
    content: str
    score: float
    stale: bool
    coverage: float = 0.0

    def as_dict(self) -> dict:
        return self.__dict__.copy()


async def search(conn: AsyncConnection, query: str, k: int = 4) -> list[Hit]:
    """Keyword and vector search, fused by reciprocal rank, then reranked.

    The reranker is deterministic: fused rank plus query-term coverage of
    the chunk, which favours chunks that answer the question directly.
    """
    q = query.strip()
    if not q:
        return []
    qv = vec(await embed(q))
    # OR the query terms so a chunk matching any of them is a keyword candidate.
    ts_query = " | ".join(sorted(set(tokens(q)))) or "cairnnomatch"
    rows = await fetch_all(conn, """
        with kw as (
          select id, row_number() over (order by ts_rank_cd(tsv, to_tsquery('english', %(tsq)s)) desc) as r
          from knowledge_chunks
          where tsv @@ to_tsquery('english', %(tsq)s)
          limit 20
        ),
        vs as (
          select id, row_number() over (order by embedding <=> %(qv)s::vector) as r
          from knowledge_chunks
          order by embedding <=> %(qv)s::vector
          limit 20
        ),
        fused as (
          select coalesce(kw.id, vs.id) as id,
                 coalesce(1.0/(60+kw.r), 0) + coalesce(1.0/(60+vs.r), 0) as rrf
          from kw full outer join vs on kw.id = vs.id
        )
        select c.id, c.source_id, s.title, c.heading, c.content, f.rrf,
               1 - (c.embedding <=> %(qv)s::vector) as cosine,
               (s.reviewed_at + make_interval(days => s.review_interval_days)) < now() as stale
        from fused f
        join knowledge_chunks c on c.id = f.id
        join knowledge_sources s on s.id = c.source_id
        order by f.rrf desc
        limit 12
    """, {"tsq": ts_query, "qv": qv})
    qt = set(tokens(q))
    hits = []
    for r in rows:
        body = set(tokens(r["content"]))
        head = set(tokens(r["heading"] or ""))
        title = set(tokens(r["title"]))
        coverage = len(qt & (body | head)) / max(1, len(qt))
        if coverage < 0.2 and float(r["cosine"]) < 0.35:
            continue  # neither the words nor the meaning match: not a source for this question
        score = (2.0 * coverage + 0.6 * len(qt & head) / max(1, len(qt)) + 0.2 * len(qt & title) / max(1, len(qt))
                 + 20 * float(r["rrf"]) + 0.5 * float(r["cosine"]))
        hits.append(Hit(str(r["id"]), str(r["source_id"]), r["title"], r["heading"], r["content"],
                        round(score, 4), bool(r["stale"]), round(coverage, 3)))
    hits.sort(key=lambda h: -h.score)
    return [h for h in hits[:k] if h.score > 0.25]
