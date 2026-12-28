"""Integration tests: PostgresGraphStore against PostgreSQL 18.

Skipped by default (marker `integration`). Uses Testcontainers when
Docker is reachable, or `ONTOS_TEST_GRAPH_DB_URL` when a database is
already running.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ontos.executor import DeterministicExecutor
from ontos.extraction.base import CandidateProvenance, CandidateTriple, RejectedCandidate
from ontos.ontology import load_ontology
from ontos.planner import Plan, SeedByEntity, TraversalStep
from ontos.runtime.models import Confidence, Entity, Fact, Provenance
from ontos.storage.base import FactAlreadyExistsError, FactNotOpenError, MissingAclError
from ontos.storage.postgres_store import PostgresGraphStore
from ontos.storage.sources import SourceRecord
from tests.compliance.test_bitemporal_integrity import CHECKS as BITEMPORAL_CHECKS
from tests.compliance.test_scan_raw_endpoint_leak import CHECKS as SCAN_LEAK_CHECKS
from tests.unit.test_storage_read_determinism import CHECKS as DETERMINISM_CHECKS

pytestmark = pytest.mark.integration

STARTER_PATH = (
    Path(__file__).resolve().parents[2] / "docs" / "ontology" / "examples" / "starter.yaml"
)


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
    store = PostgresGraphStore.from_url(postgres_url, schema="ontos_test")
    await store.initialize()
    async with store._engine.begin() as conn:
        from sqlalchemy import text

        await conn.execute(text('DROP SCHEMA IF EXISTS "ontos_test" CASCADE'))
    await store.initialize()
    try:
        yield store
    finally:
        await store.close()


def _provenance(**updates: str | None) -> Provenance:
    provenance = Provenance(
        source_id="test-source",
        extractor_id="test",
        extractor_version="0.0.0",
        confidence=Confidence.EXTRACTED,
        confidence_score=1.0,
    )
    if updates:
        return provenance.model_copy(update=updates)
    return provenance


def _make_fact(
    subject: str,
    predicate: str,
    obj: str,
    *,
    t_valid: datetime | None = None,
    acl_ref: str | None = None,
    doc_id: str | None = None,
    chunk_id: str | None = None,
) -> Fact:
    now = datetime.now(UTC)
    return Fact(
        subject_id=subject,
        predicate=predicate,
        object_id=obj,
        provenance=_provenance(doc_id=doc_id, chunk_id=chunk_id),
        t_valid=t_valid or now,
        ingested_at=now,
        acl_ref=acl_ref,
    )


def _entity(entity_id: str, name: str, entity_type: str = "Person") -> Entity:
    return Entity(
        id=entity_id,
        type=entity_type,
        canonical_name=name,
        provenance=_provenance(),
    )


async def test_initialize_is_idempotent(store: PostgresGraphStore) -> None:
    await store.initialize()
    await store.initialize()
    fact = _make_fact("A", "knows", "B")
    await store.add_fact(fact)
    assert await store.get_fact(fact.id) is not None


async def test_add_and_get_round_trips_passage_provenance(
    store: PostgresGraphStore,
) -> None:
    fact = _make_fact(
        "person:alice",
        "works_at",
        "company:acme",
        acl_ref="acl:hr",
        doc_id="doc-17",
        chunk_id="chunk-3",
    )
    await store.add_fact(fact)
    got = await store.get_fact(fact.id)
    assert got is not None
    assert got.provenance.source_id == "test-source"
    assert got.provenance.doc_id == "doc-17"
    assert got.provenance.chunk_id == "chunk-3"
    assert got.acl_ref == "acl:hr"


async def test_duplicate_add_is_rejected(store: PostgresGraphStore) -> None:
    fact = _make_fact("A", "knows", "B")
    await store.add_fact(fact)
    with pytest.raises(FactAlreadyExistsError):
        await store.add_fact(fact)


async def test_close_and_as_of(store: PostgresGraphStore) -> None:
    past = datetime.now(UTC) - timedelta(days=30)
    fact = _make_fact("A", "reports_to", "B", t_valid=past)
    await store.add_fact(fact)
    later = datetime.now(UTC)
    await store.close_fact(fact.id, t_invalid=later)
    with pytest.raises(FactNotOpenError):
        await store.close_fact(fact.id, t_invalid=later)
    assert await store.search("reports_to") == []
    when = datetime.now(UTC) - timedelta(days=15)
    hits = await store.search("reports_to", as_of=when)
    assert len(hits) == 1


async def test_supersede_is_atomic(store: PostgresGraphStore) -> None:
    old = _make_fact("A", "works_at", "B")
    new = _make_fact("A", "works_at", "C")
    await store.add_fact(old)
    await store.supersede(new, [old.id])
    closed = await store.get_fact(old.id)
    assert closed is not None
    assert closed.t_invalid == new.ingested_at
    assert closed.superseded_by == new.id
    assert await store.get_fact(new.id) is not None


async def test_search_substring_and_lexical(store: PostgresGraphStore) -> None:
    await store.upsert_entity(_entity("company:acme", "Acme Corp", "Company"))
    await store.upsert_entity(_entity("person:alice", "Alice Smith"))
    fact = _make_fact("person:alice", "works_at", "company:acme")
    await store.add_fact(fact)
    substring = await store.search("Acme", mode="substring")
    lexical = await store.search("Acme works", mode="lexical")
    assert [hit.id for hit in substring] == [fact.id]
    assert [hit.id for hit in lexical] == [fact.id]


async def test_lexical_bm25_ignores_forbidden_facts(
    store: PostgresGraphStore,
) -> None:
    visible = _make_fact(
        "person:alice", "works_at", "company:acme", acl_ref="acl:hr"
    )
    forbidden = _make_fact(
        "person:cara",
        "works_at",
        "company:secret",
        acl_ref="acl:finance",
        doc_id="doc-secret",
        chunk_id="chunk-secret",
    )
    await store.add_fact(visible)
    baseline = await store.search(
        "works_at", mode="lexical", allowed_acls=["acl:hr"]
    )
    await store.add_fact(forbidden)
    after = await store.search("works_at", mode="lexical", allowed_acls=["acl:hr"])
    assert [hit.id for hit in baseline] == [visible.id]
    assert [hit.id for hit in after] == [visible.id]


async def test_traverse_respects_depth_and_acl(store: PostgresGraphStore) -> None:
    await store.add_fact(_make_fact("A", "knows", "B"))
    await store.add_fact(_make_fact("B", "knows", "C", acl_ref="alice"))
    await store.add_fact(_make_fact("C", "knows", "D", acl_ref="alice"))
    depth1 = list(await store.traverse("A", depth=1))
    bob = list(await store.traverse("A", depth=3, acl_subject="bob"))
    alice = list(await store.traverse("A", depth=3, acl_subject="alice"))
    assert len(depth1) == 1
    assert all(fact.object_id != "C" for fact in bob)
    assert {fact.object_id for fact in alice} >= {"B", "C", "D"}


async def test_denied_caller_cannot_retrieve_or_infer_passage_facts(
    store: PostgresGraphStore,
) -> None:
    secret = _make_fact(
        "person:dana",
        "works_at",
        "company:vault",
        acl_ref="acl:finance",
        doc_id="doc-vault",
        chunk_id="chunk-9",
    )
    public = _make_fact("person:erin", "works_at", "company:open")
    await store.upsert_entity(
        _entity("person:dana", "Dana Secret"), acl_ref="acl:finance"
    )
    await store.upsert_entity(
        _entity("company:vault", "Vault LLC", "Company"), acl_ref="acl:finance"
    )
    await store.add_fact(secret)
    await store.add_fact(public)

    denied = ["acl:hr"]
    assert await store.get_visible_fact(secret.id, allowed_acls=denied) is None
    search_hits = await store.search("Vault", allowed_acls=denied)
    lexical_hits = await store.search("Vault", mode="lexical", allowed_acls=denied)
    traversed = list(
        await store.traverse("person:dana", depth=2, allowed_acls=denied)
    )
    entity_hits = await store.search_entities("Dana", allowed_acls=denied)
    facts = await store.facts_for_entity("person:dana", allowed_acls=denied)

    assert search_hits == []
    assert lexical_hits == []
    assert traversed == []
    assert entity_hits == []
    assert facts == []
    blob = " ".join(
        [
            *(hit.subject_id + hit.object_id + hit.predicate for hit in search_hits),
            *(entity.id for entity in entity_hits),
        ]
    )
    assert "dana" not in blob.lower()
    assert "vault" not in blob.lower()
    assert "doc-vault" not in blob
    assert "chunk-9" not in blob


async def test_deterministic_ppr_runs_on_postgres(store: PostgresGraphStore) -> None:
    now = datetime.now(UTC)

    def _mk(subject: str, predicate: str, obj: str) -> Fact:
        return Fact(
            subject_id=subject,
            predicate=predicate,
            object_id=obj,
            provenance=_provenance(),
            t_valid=now,
            ingested_at=now,
        )

    await store.add_fact(_mk("person:alice", "works_at", "company:acme"))
    await store.add_fact(_mk("company:acme", "acquired", "company:widget"))
    await store.add_fact(_mk("company:widget", "subsidiary_of", "company:foo"))
    ontology = load_ontology(STARTER_PATH)
    plan = Plan.build(
        seed=SeedByEntity(entity_id="person:alice"),
        steps=[TraversalStep(depth=3)],
        ontology=ontology,
    )
    result = await DeterministicExecutor().execute(plan, store)
    predicates = {hit.fact.predicate for hit in result.hits}
    assert "works_at" in predicates
    assert "acquired" in predicates
    scores = [hit.combined_score for hit in result.hits]
    assert scores == sorted(scores, reverse=True)


async def test_strict_store_rejects_public_writes(postgres_url: str) -> None:
    store = PostgresGraphStore.from_url(
        postgres_url, schema="ontos_strict", require_acl=True
    )
    await store.initialize()
    try:
        with pytest.raises(MissingAclError):
            await store.add_fact(_make_fact("A", "knows", "B"))
        with pytest.raises(MissingAclError):
            await store.upsert_entity(_entity("person:alice", "Alice"))
        with pytest.raises(MissingAclError):
            await store.register_source(SourceRecord(source_id="public-doc", acl_ref=None))
        with pytest.raises(MissingAclError):
            await store.add_candidates(
                [
                    RejectedCandidate(
                        raw_triple=CandidateTriple(
                            subject_id="person:alice",
                            subject_type="Person",
                            subject_canonical_name="Alice",
                            predicate="works_at",
                            object_id="company:acme",
                            object_type="Company",
                            object_canonical_name="Acme",
                            llm_confidence=0.4,
                        ),
                        reason="below_min_confidence",
                        provenance=CandidateProvenance(
                            source_id="public-doc",
                            extractor_id="test",
                            extractor_version="1",
                            ontology_id="starter",
                            ontology_version="1",
                            confidence_score=0.4,
                        ),
                        acl_ref=None,
                    )
                ]
            )
        assert await store.get_source_record("public-doc", acl_ref=None) is None
        await store.add_fact(_make_fact("A", "knows", "B", acl_ref="acl:hr"))
    finally:
        async with store._engine.begin() as conn:
            from sqlalchemy import text

            await conn.execute(text('DROP SCHEMA IF EXISTS "ontos_strict" CASCADE'))
        await store.close()


async def test_search_entities_treats_like_metacharacters_literally(
    store: PostgresGraphStore,
) -> None:
    await store.upsert_entity(_entity("company:percent", "100% Owned", "Company"))
    await store.upsert_entity(_entity("company:under", "under_score", "Company"))
    await store.upsert_entity(_entity("company:slash", "path\\", "Company"))
    await store.upsert_entity(_entity("company:plain", "Plain Co", "Company"))
    now = datetime.now(UTC)
    for entity_id in (
        "company:percent",
        "company:under",
        "company:slash",
        "company:plain",
    ):
        await store.add_fact(
            Fact(
                subject_id=entity_id,
                predicate="related_to",
                object_id=(
                    "company:plain" if entity_id != "company:plain" else "company:percent"
                ),
                provenance=_provenance(),
                t_valid=now,
                ingested_at=now,
            )
        )

    percent_hits = await store.search_entities("%")
    under_hits = await store.search_entities("_")
    slash_hits = await store.search_entities("\\")
    assert [entity.id for entity in percent_hits] == ["company:percent"]
    assert [entity.id for entity in under_hits] == ["company:under"]
    assert [entity.id for entity in slash_hits] == ["company:slash"]
    assert await store.search_entities("plain%") == []


async def test_shared_contract_bitemporal(store: PostgresGraphStore) -> None:
    for check in BITEMPORAL_CHECKS:
        await check(store)


async def test_shared_contract_scan_leak(store: PostgresGraphStore) -> None:
    for check in SCAN_LEAK_CHECKS:
        await check(store)


async def test_shared_contract_determinism(store: PostgresGraphStore) -> None:
    for check in DETERMINISM_CHECKS:
        await check(store)
