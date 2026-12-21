"""#125: `ontos sources backfill` CLI."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

import ontos.runtime.server
from ontos.authz import ONTOLOGY_APPROVER, VIEW, InMemoryAuthz
from ontos.cli import app
from ontos.storage.networkx_store import NetworkxStore
from tests.unit.test_source_backfill import _candidate, _fact

runner = CliRunner(env={"COLUMNS": "200", "TERM": "dumb", "NO_COLOR": "1"})

SUBJECT = "user:operator"


def _seed(path: Path) -> None:
    async def seed() -> None:
        store = NetworkxStore(path=path)
        try:
            await store.add_fact(_fact("hr/handbook.md", "acl:hr"))
            await store.add_fact(_fact("shared/plan.md", "acl:hr", subject="Person:bob"))
            await store.add_candidates([_candidate("shared/plan.md", None)])
        finally:
            await store.close()

    asyncio.run(seed())


def _registered(path: Path, source_id: str, acl_ref: str | None) -> bool:
    async def read() -> bool:
        store = NetworkxStore(path=path)
        try:
            return await store.get_source_record(source_id, acl_ref=acl_ref) is not None
        finally:
            await store.close()

    return asyncio.run(read())


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> InMemoryAuthz:
    monkeypatch.setenv("ONTOS_AUDIT_DB_URL", f"sqlite+aiosqlite:///{tmp_path / 'audit.sqlite'}")
    monkeypatch.setenv("ONTOS_AUDIT_SIGNING_KEY", "sources-backfill-cli-key")
    monkeypatch.setenv("ONTOS_STORAGE_BACKEND", "networkx")
    monkeypatch.delenv("ONTOS_STORAGE_PATH", raising=False)

    backend = InMemoryAuthz()
    backend.grant(SUBJECT, ONTOLOGY_APPROVER, "ontology")
    backend.grant(SUBJECT, VIEW, "acl:hr")
    monkeypatch.setattr(ontos.runtime.server, "build_authz", lambda config: backend)
    return backend


def _args(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "sources",
        "backfill",
        "--acting-on-behalf-of",
        SUBJECT,
        "--storage-path",
        str(tmp_path / "store.pkl"),
        *extra,
    ]


def test_dry_run_is_the_default_and_writes_nothing(tmp_path: Path, cli_env: InMemoryAuthz) -> None:
    _seed(tmp_path / "store.pkl")

    result = runner.invoke(app, _args(tmp_path))

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "dry_run": True,
        "new": [{"source_id": "hr/handbook.md", "acl_ref": "acl:hr"}],
        "already_registered": [],
        "conflicting": ["shared/plan.md"],
    }
    assert not _registered(tmp_path / "store.pkl", "hr/handbook.md", "acl:hr")


def test_apply_persists_registrations_and_reruns_cleanly(
    tmp_path: Path, cli_env: InMemoryAuthz
) -> None:
    path = tmp_path / "store.pkl"
    _seed(path)

    first = runner.invoke(app, _args(tmp_path, "--apply"))
    second = runner.invoke(app, _args(tmp_path, "--apply"))

    assert first.exit_code == 0, first.output
    assert json.loads(first.stdout)["new"] == [{"source_id": "hr/handbook.md", "acl_ref": "acl:hr"}]
    assert _registered(path, "hr/handbook.md", "acl:hr")
    assert not _registered(path, "shared/plan.md", "acl:hr")
    assert not _registered(path, "shared/plan.md", None)
    assert second.exit_code == 0, second.output
    assert json.loads(second.stdout)["new"] == []
    assert json.loads(second.stdout)["already_registered"] == [
        {"source_id": "hr/handbook.md", "acl_ref": "acl:hr"}
    ]


def test_non_approver_is_denied(tmp_path: Path, cli_env: InMemoryAuthz) -> None:
    _seed(tmp_path / "store.pkl")
    cli_env.revoke(SUBJECT, ONTOLOGY_APPROVER, "ontology")

    result = runner.invoke(app, _args(tmp_path, "--apply"))

    assert result.exit_code == 1
    assert "denied" in result.output
    assert "handbook" not in result.output
    assert not _registered(tmp_path / "store.pkl", "hr/handbook.md", "acl:hr")


def _audit_decisions(tmp_path: Path) -> list[str]:
    from sqlalchemy import select

    from ontos.audit.postgres import PostgresAuditEmitter
    from ontos.runtime.models import ArticleTwelveField

    async def read() -> list[str]:
        audit = PostgresAuditEmitter.from_url(f"sqlite+aiosqlite:///{tmp_path / 'audit.sqlite'}")
        try:
            await audit.initialize()
            assert await audit.verify_chain_async()
            async with audit._engine.connect() as conn:
                rows = (
                    await conn.execute(
                        select(audit._table.c.article12).order_by(audit._table.c.ordinal)
                    )
                ).scalars()
                return [
                    json.loads(row[ArticleTwelveField.POLICY_DECISIONS])[0]["result"]
                    for row in rows
                ]
        finally:
            await audit.close()

    return asyncio.run(read())


def test_authorization_setup_failure_is_audited(
    tmp_path: Path, cli_env: InMemoryAuthz, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(tmp_path / "store.pkl")

    def broken(config: object) -> InMemoryAuthz:
        raise RuntimeError("authz backend down")

    monkeypatch.setattr(ontos.runtime.server, "build_authz", broken)

    result = runner.invoke(app, _args(tmp_path, "--apply"))

    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert _audit_decisions(tmp_path) == ["authorization_error"]


def test_storage_setup_failure_is_audited(tmp_path: Path, cli_env: InMemoryAuthz) -> None:
    (tmp_path / "store.pkl").write_bytes(b"not a pickle")

    result = runner.invoke(app, _args(tmp_path, "--apply"))

    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert _audit_decisions(tmp_path) == ["storage_error"]


def test_requires_persistent_audit(
    tmp_path: Path, cli_env: InMemoryAuthz, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ONTOS_AUDIT_SIGNING_KEY")

    result = runner.invoke(app, _args(tmp_path))

    assert result.exit_code == 2
    assert "signing key required" in result.output
