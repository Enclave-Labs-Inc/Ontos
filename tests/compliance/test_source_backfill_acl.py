"""#125 compliance: source backfill never leaks or registers forbidden sources.

A source whose every ACL the operator cannot VIEW must not appear, be
counted, be registered, or change the audit record compared to it not
existing.
"""

from __future__ import annotations

import json

import pytest

from ontos.audit.emitter import AuditEmitter
from ontos.authz import ONTOLOGY_APPROVER, VIEW, InMemoryAuthz
from ontos.runtime.models import ArticleTwelveField
from ontos.runtime.source_backfill import SourceBackfill, backfill_sources
from ontos.storage.networkx_store import NetworkxStore
from tests.unit.test_source_backfill import _candidate, _fact

_KEY = b"source-backfill-compliance-key"


async def _run(*, include_forbidden: bool) -> tuple[SourceBackfill, dict[str, object], bool]:
    audit = AuditEmitter(_KEY)
    store = NetworkxStore()
    await store.add_fact(_fact("legal/deal.md", "acl:legal"))
    await store.add_candidates([_candidate("public/faq.md", None)])
    if include_forbidden:
        await store.add_fact(_fact("hr/investigation.md", "acl:hr", subject="Person:bob"))
        await store.add_candidates([_candidate("hr/split.md", "acl:hr")])
        await store.add_candidates([_candidate("hr/split.md", "acl:board")])

    authz = InMemoryAuthz()
    authz.grant("user:approver", ONTOLOGY_APPROVER, "ontology")
    authz.grant("user:approver", VIEW, "acl:legal")

    async def persist() -> None:
        return None

    result = await backfill_sources(
        index=store,
        registry=store,
        authz=authz,
        audit=audit,
        subject="user:approver",
        agent_identity="ontos-cli-local-operator",
        apply=True,
        persist=persist,
    )
    article12 = audit._chain[-1].article12
    for field in ArticleTwelveField:
        assert field in article12, field
    assert audit.verify_chain()
    forbidden_registered = (
        await store.get_source_record("hr/investigation.md", acl_ref="acl:hr") is not None
    )
    return result, json.loads(article12[ArticleTwelveField.TOOL_ARGUMENTS]), forbidden_registered


@pytest.mark.asyncio
async def test_forbidden_source_is_indistinguishable_from_absent() -> None:
    with_forbidden, audit_with, registered = await _run(include_forbidden=True)
    without_forbidden, audit_without, _ = await _run(include_forbidden=False)

    assert with_forbidden == without_forbidden
    assert audit_with == audit_without
    assert registered is False
