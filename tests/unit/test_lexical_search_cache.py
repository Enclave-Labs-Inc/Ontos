"""#134: lexical search reuses one index per visibility scope.

A repeat query in the same scope must not re-tokenize the corpus, must
return exactly what a fresh store returns, and every write that can change
what a scope sees must drop the cached index.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest

from ontos.runtime.models import Confidence, Entity, Fact, Provenance
from ontos.storage import lexical
from ontos.storage.networkx_store import NetworkxStore

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _provenance() -> Provenance:
    return Provenance(
        source_id="doc.md",
        extractor_id="test",
        extractor_version="1",
        confidence=Confidence.EXTRACTED,
        confidence_score=1.0,
    )


def _fact(subject: str, predicate: str, obj: str, *, n: int, acl_ref: str | None = None) -> Fact:
    return Fact(
        id=UUID(int=n),
        subject_id=subject,
        predicate=predicate,
        object_id=obj,
        provenance=_provenance(),
        t_valid=T0,
        ingested_at=T0 + timedelta(seconds=n),
        acl_ref=acl_ref,
    )


def _entity(entity_id: str, name: str, aliases: list[str] | None = None) -> Entity:
    return Entity(
        id=entity_id,
        type=entity_id.split(":")[0],
        canonical_name=name,
        aliases=aliases or [],
        provenance=_provenance(),
    )


FACTS = [
    _fact("Person:dana", "works_at", "Company:acme", n=1),
    _fact("Person:sam", "works_at", "Company:acme", n=2),
    _fact("Company:acme", "acquired", "Company:globex", n=3),
    _fact("Project:falcon", "owned_by", "Company:acme", n=4),
    _fact("Company:globex", "partnered_with", "Company:acme", n=5, acl_ref="acl:finance"),
] + [
    _fact("Company:globex", "acquired", f"Company:hr{n}", n=100 + n, acl_ref="acl:hr")
    for n in range(6)
]
ENTITIES = [
    (_entity("Person:sam", "Sam Ortiz", ["Sammy"]), None),
    (_entity("Company:acme", "Acme Corp", ["Acme"]), None),
    (_entity("Company:globex", "Globex"), None),
    (_entity("Project:falcon", "Falcon", ["Skyhawk"]), None),
]
QUERIES = ["who works at acme", "acme acquired", "sammy", "globex partnered", "skyhawk", "nothing"]
CALLERS: list[dict[str, Any]] = [
    {"acl_subject": None, "allowed_acls": None},
    {"acl_subject": "user:intern", "allowed_acls": []},
    {"acl_subject": "user:finance", "allowed_acls": ["acl:finance"]},
    {"acl_subject": "user:hr", "allowed_acls": ["acl:hr", "acl:finance"]},
    {"acl_subject": "acl:hr", "allowed_acls": None},
]
AS_OFS = [None, T0 + timedelta(days=1), T0 + timedelta(days=2)]

Write = Callable[[NetworkxStore], Awaitable[None]]


async def _load(writes: list[Write]) -> NetworkxStore:
    store = NetworkxStore()
    for fact in FACTS:
        await store.add_fact(fact)
    for entity, acl_ref in ENTITIES:
        await store.upsert_entity(entity, acl_ref=acl_ref)
    for write in writes:
        await write(store)
    return store


async def _ids(store: NetworkxStore, query: str, **caller: Any) -> list[UUID]:
    return [f.id for f in await store.search(query, mode="lexical", k=50, **caller)]


@pytest.fixture
def tokenized(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = lexical.tokenize

    def counting(text: str) -> list[str]:
        calls.append(text)
        return real(text)

    monkeypatch.setattr(lexical, "tokenize", counting)
    return calls


@pytest.mark.asyncio
async def test_repeat_query_in_same_scope_tokenizes_only_the_query(tokenized: list[str]) -> None:
    store = await _load([])
    first = await _ids(store, "acme acquired", allowed_acls=[])
    tokenized.clear()

    await _ids(store, "who works at acme", allowed_acls=[])
    again = await _ids(store, "acme acquired", allowed_acls=[])

    assert tokenized == ["who works at acme", "acme acquired"]
    assert again == first


@pytest.mark.asyncio
async def test_a_different_scope_builds_its_own_index(tokenized: list[str]) -> None:
    store = await _load([])
    await _ids(store, "acme", allowed_acls=[])
    tokenized.clear()

    await _ids(store, "acme", allowed_acls=["acl:hr"])

    assert len(tokenized) > 1


@pytest.mark.asyncio
async def test_cache_is_never_shared_across_scopes() -> None:
    store = await _load([])
    for caller in CALLERS:
        await _ids(store, "globex acquired", **caller)

    for caller in CALLERS:
        fresh = await _load([])
        assert await _ids(store, "globex acquired", **caller) == await _ids(
            fresh, "globex acquired", **caller
        ), caller
    assert await _ids(store, "globex acquired", allowed_acls=[]) == [UUID(int=3)]


async def _add(store: NetworkxStore) -> None:
    await store.add_fact(_fact("Person:lee", "works_at", "Company:acme", n=50))


async def _close(store: NetworkxStore) -> None:
    await store.close_fact(UUID(int=1), T0 + timedelta(hours=1))


async def _supersede(store: NetworkxStore) -> None:
    await store.supersede(_fact("Person:dana", "works_at", "Company:globex", n=51), [UUID(int=1)])


async def _rename(store: NetworkxStore) -> None:
    await store.upsert_entity(_entity("Company:globex", "Globex", ["Zephyr"]))


async def _acl_upgrade(store: NetworkxStore) -> None:
    await store.upsert_entity(_entity("Person:dana", "Dana"), acl_ref="acl:hr")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("write", "expected"),
    [
        (_add, [UUID(int=1), UUID(int=2), UUID(int=50)]),
        (_close, [UUID(int=2)]),
        (_supersede, [UUID(int=2), UUID(int=51)]),
        (_rename, [UUID(int=1), UUID(int=2), UUID(int=3)]),
        (_acl_upgrade, [UUID(int=2)]),
    ],
    ids=["add_fact", "close_fact", "supersede", "upsert_entity_names", "endpoint_acl_upgrade"],
)
async def test_write_that_changes_visibility_invalidates_the_scope(
    write: Write, expected: list[UUID], tokenized: list[str]
) -> None:
    query = "dana works zephyr"
    store = await _load([])
    before = await _ids(store, query, allowed_acls=[])
    await _ids(store, query, allowed_acls=[])

    await write(store)
    tokenized.clear()
    after = await _ids(store, query, allowed_acls=[])

    assert len(tokenized) > 1
    assert sorted(after) == expected
    assert after != before
    assert after == await _ids(await _load([write]), query, allowed_acls=[])


@pytest.mark.asyncio
async def test_long_lived_store_matches_a_fresh_store_for_every_scope() -> None:
    """Parity between the cached path and a fresh index, through writes and evictions."""
    store = await _load([])
    history: list[Write] = []
    for write in [None, _add, _rename, _supersede, _acl_upgrade]:
        if write is not None:
            await write(store)
            history.append(write)
        for query in QUERIES:
            for caller in CALLERS:
                for as_of in AS_OFS:
                    cached = await _ids(store, query, as_of=as_of, **caller)
                    uncached = await _ids(await _load(history), query, as_of=as_of, **caller)
                    assert cached == uncached, (write, query, caller, as_of)
