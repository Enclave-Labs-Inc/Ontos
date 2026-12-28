"""ENC-75: strict integration mode fail-closed startup and writes."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from ontos.runtime.config import RuntimeConfig
from ontos.runtime.integration import enforce_integration_mode
from ontos.runtime.models import Confidence, Fact, Provenance
from ontos.runtime.server import build_server, build_store
from ontos.storage.base import MissingAclError
from ontos.storage.networkx_store import NetworkxStore
from ontos.supersession.base import NullSupersessionPolicy


def _fact(*, acl_ref: str | None) -> Fact:
    now = datetime.now(UTC)
    return Fact(
        subject_id="person:alice",
        predicate="works_at",
        object_id="company:acme",
        provenance=Provenance(
            source_id="handbook.md",
            extractor_id="test",
            extractor_version="1",
            confidence=Confidence.EXTRACTED,
            confidence_score=1.0,
        ),
        t_valid=now,
        ingested_at=now,
        acl_ref=acl_ref,
    )


def test_default_integration_mode_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ONTOS_INTEGRATION_MODE", raising=False)
    cfg = RuntimeConfig.from_env()
    assert cfg.integration_mode == "off"
    assert cfg.auth_mode == "none"


def test_strict_mode_refuses_startup_without_jwt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ONTOS_INTEGRATION_MODE", "strict")
    monkeypatch.setenv("ONTOS_AUTH_MODE", "none")
    monkeypatch.setenv("ONTOS_AUTHZ_BACKEND", "inmemory")
    with pytest.raises(RuntimeError, match="jwt"):
        RuntimeConfig.from_env()


def test_strict_mode_refuses_startup_without_authz(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ONTOS_INTEGRATION_MODE", "strict")
    monkeypatch.setenv("ONTOS_AUTH_MODE", "jwt")
    monkeypatch.delenv("ONTOS_AUTHZ_BACKEND", raising=False)
    with pytest.raises(RuntimeError, match="authz"):
        RuntimeConfig.from_env()


def test_strict_mode_accepts_jwt_and_active_authz(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ONTOS_INTEGRATION_MODE", "strict")
    monkeypatch.setenv("ONTOS_AUTH_MODE", "jwt")
    monkeypatch.setenv("ONTOS_AUTHZ_BACKEND", "inmemory")
    cfg = RuntimeConfig.from_env()
    assert cfg.integration_mode == "strict"
    enforce_integration_mode(cfg)


def test_build_server_enforces_strict_mode_on_programmatic_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ONTOS_AUTHZ_BACKEND", "none")
    cfg = RuntimeConfig.from_env()
    strict = cfg.__class__(**{**cfg.__dict__, "integration_mode": "strict"})
    with pytest.raises(RuntimeError, match="jwt"):
        build_server(strict, store=NetworkxStore())


def test_graph_backend_alias_selects_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ONTOS_STORAGE_BACKEND", raising=False)
    monkeypatch.setenv("ONTOS_GRAPH_BACKEND", "postgres")
    monkeypatch.setenv(
        "ONTOS_GRAPH_DB_URL",
        "postgresql+asyncpg://ontos:secret@localhost:5432/enclave",
    )
    cfg = RuntimeConfig.from_env()
    assert cfg.storage_backend == "postgres"
    store = build_store(cfg)
    assert store.__class__.__name__ == "PostgresGraphStore"


def test_storage_backend_wins_over_graph_backend_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ONTOS_STORAGE_BACKEND", "networkx")
    monkeypatch.setenv("ONTOS_GRAPH_BACKEND", "postgres")
    cfg = RuntimeConfig.from_env()
    assert cfg.storage_backend == "networkx"


async def test_pipeline_require_acl_rejects_public_facts() -> None:
    from ontos.pipeline.ingest import IngestPipeline

    class _Extractor:
        id = "stub"
        version = "0"

        async def extract(self, input):  # type: ignore[no-untyped-def]
            from ontos.extraction.base import ExtractionResult

            return ExtractionResult(facts=[_fact(acl_ref=None)])

    class _Connector:
        id = "stub"
        source_kind = "text"

        async def iter_documents(self):  # type: ignore[no-untyped-def]
            from ontos.ingest.base import SourceDocument

            yield SourceDocument(source_id="doc", text="Alice works at Acme.")

    pipeline = IngestPipeline(
        connector=_Connector(),
        extractor=_Extractor(),
        resolver=None,
        store=NetworkxStore(),
        ontology=None,  # type: ignore[arg-type]
        supersession=NullSupersessionPolicy(),
        require_acl=True,
    )
    store = pipeline._store
    with pytest.raises(MissingAclError, match="acl_ref=None"):
        await pipeline.run()
    assert await store.get_source_record("doc", acl_ref=None) is None
    assert store._source_acls == set()


async def test_strict_reject_leaves_zero_source_rows() -> None:
    from ontos.pipeline.ingest import IngestPipeline

    class _Extractor:
        id = "stub"
        version = "0"

        async def extract(self, input):  # type: ignore[no-untyped-def]
            from ontos.extraction.base import ExtractionResult

            return ExtractionResult(facts=[_fact(acl_ref=None)])

    class _Connector:
        id = "stub"
        source_kind = "text"

        async def iter_documents(self):  # type: ignore[no-untyped-def]
            from ontos.ingest.base import SourceDocument

            yield SourceDocument(source_id="public-doc", text="Alice works at Acme.")

    store = NetworkxStore()
    pipeline = IngestPipeline(
        connector=_Connector(),
        extractor=_Extractor(),
        resolver=None,
        store=store,
        ontology=None,  # type: ignore[arg-type]
        supersession=NullSupersessionPolicy(),
        require_acl=True,
    )
    with pytest.raises(MissingAclError, match="acl_ref=None"):
        await pipeline.run()
    assert await store.get_source_record("public-doc", acl_ref=None) is None
    assert store._source_acls == set()
