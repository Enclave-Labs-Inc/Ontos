"""ENC-75: a caller denied a passage ACL cannot retrieve or infer its facts.

Runs against PostgresGraphStore. Marked integration because it needs
PostgreSQL 18.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest

from ontos.runtime.models import Confidence, Entity, Fact, Provenance
from ontos.storage.postgres_store import PostgresGraphStore

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def postgres_url() -> str:
    env_url = os.environ.get("ONTOS_TEST_GRAPH_DB_URL")
    if env_url:
        return env_url

    docker = pytest.importorskip("docker")
    testcontainers_postgres = pytest.importorskip("testcontainers.postgres")
    try:
        docker.from_env().ping()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Docker not reachable: {exc}")

    container = testcontainers_postgres.PostgresContainer(
        image="postgres:18", driver="asyncpg"
    )
    container.start()
    try:
        yield container.get_connection_url()
    finally:
        container.stop()


@pytest.fixture
async def store(postgres_url: str) -> AsyncIterator[PostgresGraphStore]:
    store = PostgresGraphStore.from_url(postgres_url, schema="ontos_acl")
    await store.initialize()
    async with store._engine.begin() as conn:
        from sqlalchemy import text

        await conn.execute(text('DROP SCHEMA IF EXISTS "ontos_acl" CASCADE'))
    await store.initialize()
    try:
        yield store
    finally:
        await store.close()


def _prov(doc_id: str, chunk_id: str) -> Provenance:
    return Provenance(
        source_id=f"source:{doc_id}",
        extractor_id="test",
        extractor_version="1",
        confidence=Confidence.EXTRACTED,
        confidence_score=1.0,
        doc_id=doc_id,
        chunk_id=chunk_id,
    )


async def test_denied_doc_acl_cannot_search_or_traverse_passage_facts(
    store: PostgresGraphStore,
) -> None:
    now = datetime.now(UTC)
    secret = Fact(
        subject_id="person:secret",
        predicate="knows",
        object_id="person:hidden",
        provenance=_prov("doc-secret", "chunk-hidden"),
        t_valid=now,
        ingested_at=now,
        acl_ref="acl:secret-doc",
    )
    visible = Fact(
        subject_id="person:open",
        predicate="knows",
        object_id="person:friend",
        provenance=_prov("doc-open", "chunk-open"),
        t_valid=now,
        ingested_at=now,
        acl_ref="acl:open-doc",
    )
    await store.upsert_entity(
        Entity(
            id="person:secret",
            type="Person",
            canonical_name="Secret Person",
            provenance=_prov("doc-secret", "chunk-hidden"),
        ),
        acl_ref="acl:secret-doc",
    )
    await store.upsert_entity(
        Entity(
            id="person:hidden",
            type="Person",
            canonical_name="Hidden Person",
            provenance=_prov("doc-secret", "chunk-hidden"),
        ),
        acl_ref="acl:secret-doc",
    )
    await store.add_fact(secret)
    await store.add_fact(visible)

    allowed = ["acl:open-doc"]
    assert await store.get_visible_fact(secret.id, allowed_acls=allowed) is None
    assert await store.search("Secret", allowed_acls=allowed) == []
    assert await store.search("hidden", mode="lexical", allowed_acls=allowed) == []
    assert list(await store.traverse("person:secret", allowed_acls=allowed)) == []
    assert await store.search_entities("Secret", allowed_acls=allowed) == []
    visible_hits = await store.search("knows", allowed_acls=allowed)
    assert [hit.id for hit in visible_hits] == [visible.id]
    for hit in visible_hits:
        assert hit.provenance.doc_id != "doc-secret"
        assert "secret" not in hit.subject_id
        assert "hidden" not in hit.object_id
