"""ENC-75: optional doc_id / chunk_id on fact provenance."""

from __future__ import annotations

from datetime import UTC, datetime

from ontos.ingest.base import SourceDocument
from ontos.pipeline.ingest import _stamp_passage_provenance
from ontos.runtime.models import Confidence, Fact, Provenance
from ontos.storage.neo4j_store import _edge_props_to_fact, _fact_to_edge_props
from ontos.storage.networkx_store import NetworkxStore


def _fact(**provenance_updates: str | None) -> Fact:
    now = datetime.now(UTC)
    provenance = Provenance(
        source_id="handbook.md",
        extractor_id="test",
        extractor_version="1",
        confidence=Confidence.EXTRACTED,
        confidence_score=1.0,
    )
    if provenance_updates:
        provenance = provenance.model_copy(update=provenance_updates)
    return Fact(
        subject_id="person:alice",
        predicate="works_at",
        object_id="company:acme",
        provenance=provenance,
        t_valid=now,
        ingested_at=now,
        acl_ref="acl:hr",
    )


def test_provenance_defaults_keep_source_id_only() -> None:
    fact = _fact()
    assert fact.provenance.source_id == "handbook.md"
    assert fact.provenance.doc_id is None
    assert fact.provenance.chunk_id is None


def test_legacy_provenance_payload_loads_without_passage_fields() -> None:
    payload = {
        "source_id": "legacy.txt",
        "extractor_id": "test",
        "extractor_version": "1",
        "confidence": "EXTRACTED",
        "confidence_score": 1.0,
    }
    provenance = Provenance.model_validate(payload)
    assert provenance.doc_id is None
    assert provenance.chunk_id is None
    assert provenance.source_id == "legacy.txt"


def test_pipeline_stamps_passage_ids_from_document_fields() -> None:
    doc = SourceDocument(
        source_id="handbook.md",
        text="Alice works at Acme.",
        doc_id="doc-17",
        chunk_id="chunk-3",
        acl_ref="acl:hr",
    )
    stamped = _stamp_passage_provenance(_fact(), doc)
    assert stamped.provenance.source_id == "handbook.md"
    assert stamped.provenance.doc_id == "doc-17"
    assert stamped.provenance.chunk_id == "chunk-3"


def test_pipeline_stamps_passage_ids_from_metadata() -> None:
    doc = SourceDocument(
        source_id="handbook.md",
        text="Alice works at Acme.",
        metadata={"doc_id": "doc-9", "chunk_id": "chunk-1"},
    )
    stamped = _stamp_passage_provenance(_fact(), doc)
    assert stamped.provenance.doc_id == "doc-9"
    assert stamped.provenance.chunk_id == "chunk-1"


def test_neo4j_round_trip_preserves_passage_pointers() -> None:
    fact = _fact(doc_id="doc-17", chunk_id="chunk-3")
    restored = _edge_props_to_fact(
        fact.subject_id, fact.object_id, _fact_to_edge_props(fact)
    )
    assert restored.provenance.doc_id == "doc-17"
    assert restored.provenance.chunk_id == "chunk-3"
    assert restored.provenance.source_id == "handbook.md"


def test_neo4j_legacy_edge_without_passage_properties() -> None:
    fact = _fact()
    props = _fact_to_edge_props(fact)
    props.pop("prov_doc_id")
    props.pop("prov_chunk_id")
    restored = _edge_props_to_fact(fact.subject_id, fact.object_id, props)
    assert restored.provenance.doc_id is None
    assert restored.provenance.chunk_id is None


async def test_networkx_passage_provenance_survives_reopen(tmp_path) -> None:  # type: ignore[no-untyped-def]
    fact = _fact(doc_id="doc-17", chunk_id="chunk-3")
    path = tmp_path / "passage.pkl"
    writer = NetworkxStore(path=path)
    await writer.add_fact(fact)
    await writer.close()

    reader = NetworkxStore(path=path)
    try:
        restored = await reader.get_fact(fact.id)
        assert restored is not None
        assert restored.provenance.doc_id == "doc-17"
        assert restored.provenance.chunk_id == "chunk-3"
    finally:
        await reader.close()
