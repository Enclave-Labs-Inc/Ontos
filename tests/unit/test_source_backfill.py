"""#125: audited source-registry backfill for sources ingested before #120."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from ontos.audit.emitter import AuditEmitter
from ontos.authz import ONTOLOGY_APPROVER, VIEW, InMemoryAuthz
from ontos.extraction import CandidateProvenance, CandidateTriple, RejectedCandidate
from ontos.runtime.models import ArticleTwelveField, Confidence, Fact, Provenance
from ontos.runtime.scoped_reingest import _scope_reference
from ontos.runtime.source_backfill import (
    SourceBackfill,
    SourceBackfillDeniedError,
    backfill_sources,
)
from ontos.storage.networkx_store import NetworkxStore
from ontos.storage.sources import SourceRecord

SUBJECT = "user:operator"
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _fact(source_id: str, acl_ref: str | None, subject: str = "Person:alice") -> Fact:
    return Fact(
        subject_id=subject,
        predicate="works_at",
        object_id="Company:acme",
        provenance=Provenance(
            source_id=source_id,
            extractor_id="test",
            extractor_version="1",
            confidence=Confidence.EXTRACTED,
            confidence_score=1.0,
        ),
        t_valid=T0,
        ingested_at=T0,
        acl_ref=acl_ref,
    )


def _candidate(source_id: str, acl_ref: str | None) -> RejectedCandidate:
    return RejectedCandidate(
        raw_triple=CandidateTriple(
            subject_id="acme",
            subject_type="Company",
            subject_canonical_name="Acme",
            predicate="acquired",
            object_id="globex",
            object_type="Company",
            object_canonical_name="Globex",
            llm_confidence=0.9,
        ),
        reason="pattern_not_in_ontology",
        provenance=CandidateProvenance(
            source_id=source_id,
            extractor_id="test",
            extractor_version="1",
            ontology_id="ontos.starter",
            ontology_version="0.1",
            confidence_score=0.9,
        ),
        acl_ref=acl_ref,
    )


def _authz(*acls: str) -> InMemoryAuthz:
    authz = InMemoryAuthz()
    authz.grant(SUBJECT, ONTOLOGY_APPROVER, "ontology")
    for acl in acls:
        authz.grant(SUBJECT, VIEW, acl)
    return authz


class _Persist:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self) -> None:
        self.calls += 1


async def _backfill(
    store: Any,
    audit: AuditEmitter,
    *,
    apply: bool,
    authz: Any = None,
    persist: _Persist | None = None,
) -> SourceBackfill:
    return await backfill_sources(
        index=store,
        registry=store,
        authz=_authz("acl:hr", "acl:finance") if authz is None else authz,
        audit=audit,
        subject=SUBJECT,
        agent_identity="ontos-cli-local-operator",
        apply=apply,
        persist=persist or _Persist(),
    )


def _audits(audit: AuditEmitter) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for record in audit._chain:
        assert record.article12[ArticleTwelveField.TOOL_INVOKED] == "ontos.sources.backfill"
        decision = json.loads(record.article12[ArticleTwelveField.POLICY_DECISIONS])[0]["result"]
        arguments = json.loads(record.article12[ArticleTwelveField.TOOL_ARGUMENTS])
        out.append((decision, arguments))
    return out


async def _seed_pre_registry_store(store: Any) -> None:
    """Facts and candidates written before #120: nothing registered."""
    # A closed fact is still provenance of the source.
    closed = _fact("hr/handbook.md", "acl:hr")
    await store.add_fact(closed)
    await store.close_fact(closed.id, T0)
    await store.add_candidates([_candidate("public/faq.md", None)])
    # Same source id under two ACLs, once on a fact and once on a candidate.
    await store.add_fact(_fact("shared/plan.md", "acl:hr", subject="Person:bob"))
    await store.add_candidates([_candidate("shared/plan.md", "acl:finance")])


async def check_backfill_contract(store: Any) -> None:
    """The #125 acceptance criteria against any registry-capable store."""
    await _seed_pre_registry_store(store)
    hr = SourceRecord("hr/handbook.md", "acl:hr")
    public = SourceRecord("public/faq.md", None)

    # Dry run writes nothing.
    audit = AuditEmitter(b"backfill-test-key")
    persist = _Persist()
    dry = await _backfill(store, audit, apply=False, persist=persist)
    assert dry == SourceBackfill(
        applied=False,
        new=(hr, public),
        already_registered=(),
        conflicting=("shared/plan.md",),
    )
    assert persist.calls == 0
    for pair in (hr, public):
        assert await store.get_source_record(pair.source_id, acl_ref=pair.acl_ref) is None

    # Apply registers the single-ACL sources and never the conflict.
    persist = _Persist()
    applied = await _backfill(store, audit, apply=True, persist=persist)
    assert applied.new == (hr, public)
    assert applied.conflicting == ("shared/plan.md",)
    assert persist.calls == 1
    assert await store.get_source_record("hr/handbook.md", acl_ref="acl:hr") == hr
    assert await store.get_source_record("public/faq.md", acl_ref=None) == public
    assert await store.get_source_record("shared/plan.md", acl_ref="acl:hr") is None
    assert await store.get_source_record("shared/plan.md", acl_ref="acl:finance") is None

    # Idempotent: a second run converges to the same state with nothing new.
    again = await _backfill(store, audit, apply=True)
    assert again == SourceBackfill(
        applied=True,
        new=(),
        already_registered=(hr, public),
        conflicting=("shared/plan.md",),
    )
    assert await store.get_source_record("shared/plan.md", acl_ref="acl:hr") is None

    audits = _audits(audit)
    assert [decision for decision, _ in audits] == ["allow", "allow", "allow"]
    assert audits[0][1] == {
        "identity_assurance": "operator_asserted",
        "apply": False,
        "new_count": 2,
        "already_registered_count": 0,
        "conflicting_count": 1,
        "scope_ref": _scope_reference(audit, [hr, public]),
    }
    assert audits[2][1]["scope_ref"] is None
    # Counts and a keyed scope only: no raw source ids or ACLs.
    raw = json.dumps([arguments for _, arguments in audits])
    for secret in ("handbook", "faq", "plan", "acl:hr", "acl:finance"):
        assert secret not in raw


@pytest.mark.asyncio
async def test_backfill_contract_on_networkx() -> None:
    await check_backfill_contract(NetworkxStore())


@pytest.mark.asyncio
async def test_conflict_with_a_hidden_acl_is_still_never_registered() -> None:
    store = NetworkxStore()
    await store.add_fact(_fact("shared/plan.md", "acl:hr"))
    await store.add_candidates([_candidate("shared/plan.md", "acl:legal")])

    result = await _backfill(store, AuditEmitter(b"k"), apply=True)

    assert result.new == ()
    assert result.conflicting == ("shared/plan.md",)
    assert await store.get_source_record("shared/plan.md", acl_ref="acl:hr") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("authz", [None, InMemoryAuthz()], ids=["no-backend", "no-role"])
async def test_denied_runs_are_audited_and_write_nothing(authz: InMemoryAuthz | None) -> None:
    store = NetworkxStore()
    await store.add_fact(_fact("hr/handbook.md", "acl:hr"))
    audit = AuditEmitter(b"k")

    with pytest.raises(SourceBackfillDeniedError):
        await backfill_sources(
            index=store,
            registry=store,
            authz=authz,
            audit=audit,
            subject=SUBJECT,
            agent_identity="ontos-cli-local-operator",
            apply=True,
            persist=_Persist(),
        )

    assert [decision for decision, _ in _audits(audit)] == ["deny"]
    assert await store.get_source_record("hr/handbook.md", acl_ref="acl:hr") is None


@pytest.mark.asyncio
async def test_authorization_failure_is_audited() -> None:
    class _Broken(InMemoryAuthz):
        async def list_authorized_objects(self, subject: str, relation: str) -> list[str]:
            raise RuntimeError("authz down")

    authz = _Broken()
    authz.grant(SUBJECT, ONTOLOGY_APPROVER, "ontology")
    audit = AuditEmitter(b"k")

    with pytest.raises(RuntimeError):
        await _backfill(NetworkxStore(), audit, apply=True, authz=authz)

    assert [decision for decision, _ in _audits(audit)] == ["authorization_error"]


@pytest.mark.asyncio
async def test_storage_and_persistence_failures_are_audited() -> None:
    class _BrokenIndex(NetworkxStore):
        async def provenance_sources(self) -> set[SourceRecord]:
            raise RuntimeError("store down")

    async def failing_persist() -> None:
        raise OSError("disk full")

    audit = AuditEmitter(b"k")
    with pytest.raises(RuntimeError):
        await _backfill(_BrokenIndex(), audit, apply=False)

    store = NetworkxStore()
    await store.add_fact(_fact("hr/handbook.md", "acl:hr"))
    with pytest.raises(OSError):
        await backfill_sources(
            index=store,
            registry=store,
            authz=_authz("acl:hr"),
            audit=audit,
            subject=SUBJECT,
            agent_identity="ontos-cli-local-operator",
            apply=True,
            persist=failing_persist,
        )

    assert [decision for decision, _ in _audits(audit)] == ["storage_error", "storage_error"]
