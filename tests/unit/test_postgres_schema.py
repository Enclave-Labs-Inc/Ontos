"""ENC-75: idempotent Postgres DDL and schema-name checks."""

from __future__ import annotations

import pytest

from ontos.storage.postgres_store import (
    escape_like_pattern,
    load_schema_sql,
    normalize_postgres_url,
    validate_schema_name,
)


def test_schema_sql_is_idempotent_and_covers_required_columns() -> None:
    sql = load_schema_sql("ontos")
    assert "CREATE SCHEMA IF NOT EXISTS" in sql
    assert "CREATE TABLE IF NOT EXISTS" in sql
    assert "ADD COLUMN IF NOT EXISTS prov_doc_id" in sql
    assert "ADD COLUMN IF NOT EXISTS prov_chunk_id" in sql
    for column in (
        "t_valid",
        "t_invalid",
        "ingested_at",
        "superseded_by",
        "acl_ref",
        "prov_source_id",
        "prov_doc_id",
        "prov_chunk_id",
    ):
        assert column in sql
    # Running the renderer twice yields the same statements.
    assert load_schema_sql("ontos") == sql
    assert '"ontos"' in sql


def test_schema_name_rejects_injection() -> None:
    with pytest.raises(ValueError, match="schema"):
        validate_schema_name("ontos;drop")
    with pytest.raises(ValueError, match="schema"):
        load_schema_sql('ontos"')


def test_normalize_postgres_url_requires_async_driver() -> None:
    assert (
        normalize_postgres_url("postgresql://ontos@localhost/enclave")
        == "postgresql+asyncpg://ontos@localhost/enclave"
    )
    with pytest.raises(RuntimeError, match="async"):
        normalize_postgres_url("postgresql+psycopg://ontos@localhost/enclave")


def test_normalize_postgres_url_error_omits_credentials() -> None:
    secret = "super-secret-password"
    url = f"postgresql+psycopg://ontos:{secret}@db.example:5432/enclave"
    with pytest.raises(RuntimeError) as exc_info:
        normalize_postgres_url(url)
    message = str(exc_info.value)
    assert secret not in message
    assert url not in message
    assert "psycopg" in message or "postgresql+psycopg" in message


def test_escape_like_pattern_escapes_metacharacters() -> None:
    assert escape_like_pattern("%") == "\\%"
    assert escape_like_pattern("_") == "\\_"
    assert escape_like_pattern("\\") == "\\\\"
    assert escape_like_pattern("a%b_c\\") == "a\\%b\\_c\\\\"
