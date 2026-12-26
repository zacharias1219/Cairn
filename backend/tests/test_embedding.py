"""One interface for embeddings: the local one by default, another by configuration."""

from __future__ import annotations

import uuid

import pytest

from cairn.config import get_settings
from cairn.db.core import tenant_tx
from cairn.knowledge import embed as embeddings
from cairn.knowledge.store import search, upsert_source

from .helpers import one


class Synonyms:
    """Knows that a torch is a flashlight, which word matching cannot."""

    async def embed(self, text: str) -> list[float]:
        v = [0.0] * embeddings.DIM
        v[0 if {"torch", "flashlight"} & set(text.lower().split()) else 1] = 1.0
        return v


class Short:
    async def embed(self, text: str) -> list[float]:
        return [1.0, 0.0]


@pytest.fixture
def configured(monkeypatch):
    def use(cls):
        monkeypatch.setattr(get_settings(), "embedder", f"{__name__}:{cls.__name__}")
        embeddings.embedder.cache_clear()
    yield use
    embeddings.embedder.cache_clear()


async def test_a_configured_embedder_is_used_and_the_index_can_be_rebuilt(database, configured):
    from cairn.knowledge.store import reindex
    from cairn.tenancy import provision

    tid = await provision("Lamps", f"lamps-{uuid.uuid4().hex[:6]}")
    async with tenant_tx(tid) as conn:
        await upsert_source(conn, tid, title="Lighting", owner="QA", content="A flashlight is included")
        assert await search(conn, "torch") == []
    configured(Synonyms)
    await reindex(tid)
    async with tenant_tx(tid) as conn:
        assert [h.title for h in await search(conn, "torch")] == ["Lighting"]


async def test_a_vector_of_the_wrong_size_is_refused(database, configured):
    configured(Short)
    with pytest.raises(ValueError, match="384"):
        await embeddings.embed("anything")


async def test_memory_is_embedded_without_personal_details(acme, sandbox, configured, monkeypatch):
    from cairn.memory.store import remember
    from cairn.outcomes.engine import close_conversation

    from .helpers import new_conversation, say

    seen = []

    class Recorder(Synonyms):
        async def embed(self, text):
            seen.append(text)
            return await super().embed(text)
    monkeypatch.setitem(globals(), "Recorder", Recorder)
    configured(Recorder)
    email = f"m{uuid.uuid4().hex[:8]}@example.com"
    cid = await new_conversation(acme, email)
    await say(acme, cid, f"Do gift cards expire? Write to {email}", email)
    await close_conversation(acme, cid)
    assert await remember(acme, cid) and seen and not any(email in s for s in seen)
    assert await one(acme, "select 1 from memory_items where source_conversation_id=%s", (cid,))
