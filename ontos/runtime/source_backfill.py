"""Backfill the source registry for sources ingested before it existed (#125).

Derives `(source_id, acl_ref)` pairs from the provenance stamped on stored
facts and candidates. A source id seen under more than one ACL is reported
and never registered: which ACL it was ingested with cannot be told apart
from a later re-ingest under another one.
"""

from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from ontos.audit.base import AuditSink, emit_record
from ontos.authz import ONTOLOGY_APPROVER, VIEW, AuthzBackend
from ontos.runtime.scoped_reingest import _scope_reference
from ontos.storage.sources import SourceProvenanceIndex, SourceRecord, SourceRegistry

BackfillDecision = Literal["allow", "deny", "authorization_error", "storage_error"]


class SourceBackfillDeniedError(PermissionError):
    """Source-registry backfill was not authorized."""


@dataclass(frozen=True)
class SourceBackfill:
    """Outcome of one backfill run; `new` is what was (or, on a dry run, would be) registered."""

    applied: bool
    new: tuple[SourceRecord, ...]
    already_registered: tuple[SourceRecord, ...]
    conflicting: tuple[str, ...]


def _sorted(sources: set[SourceRecord]) -> tuple[SourceRecord, ...]:
    return tuple(sorted(sources, key=lambda item: (item.source_id, item.acl_ref or "")))


async def _emit(
    audit: AuditSink,
    *,
    subject: str,
    agent_identity: str,
    decision: BackfillDecision,
    apply: bool,
    identity_assurance: str,
    started: float,
    result: SourceBackfill | None = None,
) -> None:
    arguments: dict[str, object] = {"identity_assurance": identity_assurance, "apply": apply}
    if result is not None:
        arguments.update(
            new_count=len(result.new),
            already_registered_count=len(result.already_registered),
            conflicting_count=len(result.conflicting),
            scope_ref=_scope_reference(audit, result.new) if result.new else None,
        )
    await emit_record(
        audit,
        query_id=None,
        agent_identity=agent_identity,
        acting_on_behalf_of=subject or None,
        query_text="source registry backfill",
        tool_invoked="ontos.sources.backfill",
        tool_arguments=arguments,
        result_fact_ids=[],
        latency_ms=(time.perf_counter() - started) * 1000,
        model_versions={"component": "source-backfill-v1"},
        policy_decisions=[{"policy": "source_backfill", "result": decision}],
    )


async def audit_source_backfill_setup_failure(
    *,
    audit: AuditSink,
    subject: str,
    agent_identity: str,
    decision: Literal["authorization_error", "storage_error"],
    apply: bool,
    identity_assurance: str = "operator_asserted",
) -> None:
    """Audit a backfill that never ran because authz or storage could not be set up."""
    await _emit(
        audit,
        subject=subject,
        agent_identity=agent_identity,
        decision=decision,
        apply=apply,
        identity_assurance=identity_assurance,
        started=time.perf_counter(),
    )


async def backfill_sources(
    *,
    index: SourceProvenanceIndex,
    registry: SourceRegistry,
    authz: AuthzBackend | None,
    audit: AuditSink,
    subject: str,
    agent_identity: str,
    apply: bool,
    persist: Callable[[], Awaitable[None]],
    identity_assurance: str = "operator_asserted",
) -> SourceBackfill:
    """Register unregistered single-ACL sources the operator may VIEW.

    Requires ontology_approver. Without `apply` nothing is written.
    `persist` runs after the registrations of an applied run. Every
    outcome is Article-12 audited, with counts and a keyed scope only.
    """
    started = time.perf_counter()

    async def emit(decision: BackfillDecision, result: SourceBackfill | None = None) -> None:
        await _emit(
            audit,
            subject=subject,
            agent_identity=agent_identity,
            decision=decision,
            apply=apply,
            identity_assurance=identity_assurance,
            started=started,
            result=result,
        )

    if not subject.strip() or authz is None:
        await emit("deny")
        raise SourceBackfillDeniedError("Source backfill denied")

    try:
        has_role = await authz.check(subject, ONTOLOGY_APPROVER, "ontology")
        allowed = set(await authz.list_authorized_objects(subject, VIEW)) if has_role else set()
    except Exception:
        await emit("authorization_error")
        raise
    if not has_role:
        await emit("deny")
        raise SourceBackfillDeniedError("Source backfill denied")

    try:
        acls_by_source: defaultdict[str, set[str | None]] = defaultdict(set)
        for pair in await index.provenance_sources():
            acls_by_source[pair.source_id].add(pair.acl_ref)

        new: set[SourceRecord] = set()
        already: set[SourceRecord] = set()
        conflicting: set[str] = set()
        for source_id, acls in acls_by_source.items():
            # Sources whose every ACL is hidden from the operator stay invisible.
            if not any(acl is None or acl in allowed for acl in acls):
                continue
            if len(acls) > 1:
                conflicting.add(source_id)
                continue
            pair = SourceRecord(source_id, next(iter(acls)))
            stored = await registry.get_source_record(source_id, acl_ref=pair.acl_ref)
            (already if stored == pair else new).add(pair)

        result = SourceBackfill(
            applied=apply,
            new=_sorted(new),
            already_registered=_sorted(already),
            conflicting=tuple(sorted(conflicting)),
        )
        if apply:
            for pair in result.new:
                await registry.register_source(pair)
            await persist()
    except Exception:
        await emit("storage_error")
        raise

    await emit("allow", result)
    return result
