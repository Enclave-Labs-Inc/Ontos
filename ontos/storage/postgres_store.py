"""PostgreSQL GraphStore for sharing one database with `enclave`.

Entities are rows in `{schema}.entities`. Facts are rows in
`{schema}.facts` with bitemporal columns, ACL, and provenance,
including optional `doc_id` / `chunk_id` passage pointers.

ACL filters run in SQL before a fact is returned. BM25 statistics
are computed in process over that visible corpus only, using the
same `ontos.storage.lexical` scorer as NetworkX and Neo4j.

Traversal is breadth-first, one hop per query, and never expands a
forbidden edge. Personalized PageRank in `DeterministicExecutor`
therefore sees the same permission-filtered neighbourhood it sees
on the other backends.

`initialize()` applies `postgres_schema.sql` idempotently.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from datetime import datetime
from importlib.resources import files
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from ontos.extraction.base import RejectedCandidate
from ontos.resolver.base import MergeRecord
from ontos.runtime.models import Confidence, Entity, Fact, Provenance
from ontos.storage.base import (
    CrossAclUpsertError,
    FactAlreadyExistsError,
    FactNotOpenError,
    MissingAclError,
    StorageError,
    StoredCandidate,
    candidate_source_key,
    candidate_storage_id,
    decode_candidate_cursor,
)
from ontos.storage.lexical import SearchMode, rank_bm25
from ontos.storage.models import GraphScan, StoredEntity
from ontos.storage.sources import SourceAclConflictError, SourceRecord

log = structlog.get_logger(__name__)

_MAX_TRAVERSAL_DEPTH = 10
_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DEFAULT_SCHEMA = "ontos"


def validate_schema_name(schema: str) -> str:
    """Reject schema names that cannot be interpolated as identifiers."""
    if not _SCHEMA_RE.fullmatch(schema):
        raise ValueError(
            f"invalid Postgres schema name {schema!r}; "
            "use letters, digits, and underscores, starting with a letter"
        )
    return schema


def load_schema_sql(schema: str = _DEFAULT_SCHEMA) -> str:
    """Return the idempotent DDL with `schema` substituted."""
    quoted = f'"{validate_schema_name(schema)}"'
    raw = files("ontos.storage").joinpath("postgres_schema.sql").read_text(encoding="utf-8")
    return raw.replace("__SCHEMA__", quoted)


def normalize_postgres_url(db_url: str) -> str:
    """Require an async driver, rewriting postgres:// and postgresql://."""
    if db_url.startswith("postgres://"):
        db_url = "postgresql://" + db_url[len("postgres://") :]
    if db_url.startswith("postgresql://"):
        db_url = "postgresql+asyncpg://" + db_url[len("postgresql://") :]
    if "+asyncpg" not in db_url:
        scheme = urlsplit(db_url).scheme or "unknown"
        raise RuntimeError(
            "graph DB URL must use an async driver "
            f"(postgresql+asyncpg://); got scheme {scheme!r}"
        )
    return db_url


def escape_like_pattern(value: str) -> str:
    """Escape LIKE metacharacters so `%`, `_`, and `\\` match literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _as_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    raise StorageError(f"expected datetime, got {type(value)!r}")


def _as_uuid(value: Any) -> UUID | None:
    if value is None:
        return None
    if isinstance(value, UUID):
        return value
    return UUID(str(value))


def _json_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        loaded = json.loads(value)
        return [str(item) for item in loaded]
    return [str(item) for item in value]


def _json_dict(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if isinstance(value, str):
        loaded = json.loads(value)
        return {str(k): str(v) for k, v in loaded.items()}
    return {str(k): str(v) for k, v in dict(value).items()}


def _row_to_fact(row: Any) -> Fact:
    mapping = row._mapping if hasattr(row, "_mapping") else row
    t_valid = _as_datetime(mapping["t_valid"])
    ingested_at = _as_datetime(mapping["ingested_at"])
    assert t_valid is not None
    assert ingested_at is not None
    fact_id = _as_uuid(mapping["id"])
    assert fact_id is not None
    return Fact(
        id=fact_id,
        subject_id=mapping["subject_id"],
        predicate=mapping["predicate"],
        object_id=mapping["object_id"],
        provenance=Provenance(
            source_id=mapping["prov_source_id"],
            extractor_id=mapping["prov_extractor_id"],
            extractor_version=mapping["prov_extractor_version"],
            ontology_id=mapping["prov_ontology_id"] or "",
            ontology_version=mapping["prov_ontology_version"] or "",
            confidence=Confidence(mapping["prov_confidence"]),
            confidence_score=float(mapping["prov_confidence_score"]),
            mapped_from_predicate=mapping["prov_mapped_from_predicate"],
            doc_id=mapping.get("prov_doc_id"),
            chunk_id=mapping.get("prov_chunk_id"),
        ),
        t_valid=t_valid,
        t_invalid=_as_datetime(mapping["t_invalid"]),
        ingested_at=ingested_at,
        superseded_by=_as_uuid(mapping["superseded_by"]),
        acl_ref=mapping["acl_ref"],
    )


def _row_to_entity(row: Any) -> StoredEntity:
    mapping = row._mapping if hasattr(row, "_mapping") else row
    return StoredEntity(
        id=mapping["id"],
        type=mapping["type"],
        canonical_name=mapping["canonical_name"],
        aliases=_json_list(mapping["aliases"]),
        properties=_json_dict(mapping["properties"]),
        provenance_source_id=mapping["provenance_source_id"],
        provenance_extractor_id=mapping["provenance_extractor_id"],
        acl_ref=mapping["acl_ref"],
    )


def _read_order(fact: Fact) -> tuple[float, str]:
    return fact.ingested_at.timestamp(), str(fact.id)


def _acl_params(
    acl_subject: str | None,
    allowed_acls: list[str] | None,
) -> dict[str, object]:
    return {
        "use_allowed": allowed_acls is not None,
        "allowed_acls": list(allowed_acls or []),
        "acl_subject": acl_subject,
    }


class PostgresGraphStore:
    """`GraphStore` against PostgreSQL 18 via SQLAlchemy async + asyncpg."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        schema: str = _DEFAULT_SCHEMA,
        require_acl: bool = False,
    ) -> None:
        self._engine = engine
        self._schema = validate_schema_name(schema)
        self._q = f'"{self._schema}"'
        self._require_acl = require_acl

    @classmethod
    def from_url(
        cls,
        db_url: str,
        *,
        schema: str = _DEFAULT_SCHEMA,
        require_acl: bool = False,
    ) -> PostgresGraphStore:
        engine = create_async_engine(normalize_postgres_url(db_url), future=True)
        return cls(engine, schema=schema, require_acl=require_acl)

    def _acl_clause(self, column: str) -> str:
        return f"""
            (
                {column} IS NULL
                OR (:use_allowed AND {column} = ANY(:allowed_acls))
                OR (
                    NOT :use_allowed
                    AND CAST(:acl_subject AS text) IS NOT NULL
                    AND {column} = :acl_subject
                )
            )
        """

    def _alive_clause(self, alias: str = "f") -> str:
        return f"""
            (
                (CAST(:as_of AS timestamptz) IS NULL AND {alias}.t_invalid IS NULL)
                OR (
                    CAST(:as_of AS timestamptz) IS NOT NULL
                    AND {alias}.t_valid <= CAST(:as_of AS timestamptz)
                    AND (
                        {alias}.t_invalid IS NULL
                        OR {alias}.t_invalid > CAST(:as_of AS timestamptz)
                    )
                )
            )
        """

    def _visible_fact_clause(self) -> str:
        return f"""
            {self._alive_clause("f")}
            AND {self._acl_clause("f.acl_ref")}
            AND {self._acl_clause("s.acl_ref")}
            AND {self._acl_clause("o.acl_ref")}
        """

    def _reject_missing_acl(self, acl_ref: str | None, *, what: str) -> None:
        if self._require_acl and acl_ref is None:
            raise MissingAclError(
                f"strict integration mode rejects {what} with acl_ref=None"
            )

    async def initialize(self) -> None:
        """Create schema, tables, and indexes idempotently."""
        sql = load_schema_sql(self._schema)
        statements = [part.strip() for part in sql.split(";") if part.strip()]
        async with self._engine.begin() as conn:
            for statement in statements:
                if statement.startswith("--"):
                    # Keep going: comments may sit above a statement.
                    body = "\n".join(
                        line
                        for line in statement.splitlines()
                        if not line.strip().startswith("--")
                    ).strip()
                    if not body:
                        continue
                    statement = body
                await conn.execute(text(statement))

    async def add_fact(self, fact: Fact) -> None:
        self._reject_missing_acl(fact.acl_ref, what="fact write")
        try:
            async with self._engine.begin() as conn:
                await self._insert_fact(conn, fact)
        except IntegrityError as exc:
            raise FactAlreadyExistsError(f"fact {fact.id} is already stored") from exc

    async def _ensure_endpoint(self, conn: Any, entity_id: str) -> None:
        await conn.execute(
            text(
                f"""
                INSERT INTO {self._q}.entities (id, canonical_name)
                VALUES (:id, :id)
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {"id": entity_id},
        )

    async def _insert_fact(self, conn: Any, fact: Fact) -> None:
        await self._ensure_endpoint(conn, fact.subject_id)
        await self._ensure_endpoint(conn, fact.object_id)
        await conn.execute(
            text(
                f"""
                INSERT INTO {self._q}.facts (
                    id, subject_id, object_id, predicate,
                    t_valid, t_invalid, ingested_at, superseded_by, acl_ref,
                    prov_source_id, prov_extractor_id, prov_extractor_version,
                    prov_ontology_id, prov_ontology_version,
                    prov_confidence, prov_confidence_score,
                    prov_mapped_from_predicate, prov_doc_id, prov_chunk_id
                ) VALUES (
                    :id, :subject_id, :object_id, :predicate,
                    :t_valid, :t_invalid, :ingested_at, :superseded_by, :acl_ref,
                    :prov_source_id, :prov_extractor_id, :prov_extractor_version,
                    :prov_ontology_id, :prov_ontology_version,
                    :prov_confidence, :prov_confidence_score,
                    :prov_mapped_from_predicate, :prov_doc_id, :prov_chunk_id
                )
                """
            ),
            {
                "id": fact.id,
                "subject_id": fact.subject_id,
                "object_id": fact.object_id,
                "predicate": fact.predicate,
                "t_valid": fact.t_valid,
                "t_invalid": fact.t_invalid,
                "ingested_at": fact.ingested_at,
                "superseded_by": fact.superseded_by,
                "acl_ref": fact.acl_ref,
                "prov_source_id": fact.provenance.source_id,
                "prov_extractor_id": fact.provenance.extractor_id,
                "prov_extractor_version": fact.provenance.extractor_version,
                "prov_ontology_id": fact.provenance.ontology_id,
                "prov_ontology_version": fact.provenance.ontology_version,
                "prov_confidence": fact.provenance.confidence.value,
                "prov_confidence_score": fact.provenance.confidence_score,
                "prov_mapped_from_predicate": fact.provenance.mapped_from_predicate,
                "prov_doc_id": fact.provenance.doc_id,
                "prov_chunk_id": fact.provenance.chunk_id,
            },
        )

    async def upsert_entity(self, entity: Entity, *, acl_ref: str | None = None) -> None:
        self._reject_missing_acl(acl_ref, what="entity write")
        async with self._engine.begin() as conn:
            locked = await conn.execute(
                text(
                    f"""
                    INSERT INTO {self._q}.entities (id, upsert_count)
                    VALUES (:id, 1)
                    ON CONFLICT (id) DO UPDATE
                    SET upsert_count = {self._q}.entities.upsert_count + 1
                    RETURNING type, acl_ref
                    """
                ),
                {"id": entity.id},
            )
            row = locked.first()
            prev_type = row[0] if row is not None else None
            prev_acl = row[1] if row is not None else None
            if prev_acl is not None and prev_acl != acl_ref:
                log.warning(
                    "cross-acl-upsert-rejected",
                    entity_id=entity.id,
                    stored_acl=prev_acl,
                    attempted_acl=acl_ref,
                )
                raise CrossAclUpsertError(
                    entity_id=entity.id,
                    stored_acl=prev_acl,
                    attempted_acl=acl_ref,
                )
            await conn.execute(
                text(
                    f"""
                    UPDATE {self._q}.entities
                    SET type = :type,
                        canonical_name = :canonical_name,
                        aliases = CAST(:aliases AS jsonb),
                        properties = CAST(:properties AS jsonb),
                        provenance_source_id = :provenance_source_id,
                        provenance_extractor_id = :provenance_extractor_id,
                        acl_ref = COALESCE(acl_ref, :acl_ref)
                    WHERE id = :id
                    """
                ),
                {
                    "id": entity.id,
                    "type": entity.type,
                    "canonical_name": entity.canonical_name,
                    "aliases": json.dumps(list(entity.aliases)),
                    "properties": json.dumps(dict(entity.properties), sort_keys=True),
                    "provenance_source_id": entity.provenance.source_id,
                    "provenance_extractor_id": entity.provenance.extractor_id,
                    "acl_ref": acl_ref,
                },
            )
        if prev_type is not None and prev_type != entity.type:
            log.warning(
                "entity-type-overwrite",
                entity_id=entity.id,
                previous_type=prev_type,
                new_type=entity.type,
                canonical_name=entity.canonical_name,
            )

    async def close_fact(
        self,
        fact_id: UUID,
        t_invalid: datetime,
        superseded_by: UUID | None = None,
    ) -> None:
        async with self._engine.begin() as conn:
            closed = await self._close_fact(conn, fact_id, t_invalid, superseded_by)
            if closed:
                return
            existing = await conn.execute(
                text(f"SELECT t_invalid FROM {self._q}.facts WHERE id = :id"),
                {"id": fact_id},
            )
            row = existing.first()
            if row is not None:
                raise FactNotOpenError(f"fact {fact_id} is already closed")

    async def _close_fact(
        self,
        conn: Any,
        fact_id: UUID,
        t_invalid: datetime,
        superseded_by: UUID | None,
    ) -> bool:
        result = await conn.execute(
            text(
                f"""
                UPDATE {self._q}.facts
                SET t_invalid = :t_invalid,
                    superseded_by = :superseded_by
                WHERE id = :id AND t_invalid IS NULL
                """
            ),
            {"id": fact_id, "t_invalid": t_invalid, "superseded_by": superseded_by},
        )
        return bool(result.rowcount)

    async def supersede(self, new_fact: Fact, closes: Sequence[UUID]) -> None:
        self._reject_missing_acl(new_fact.acl_ref, what="fact write")
        try:
            async with self._engine.begin() as conn:
                await self._insert_fact(conn, new_fact)
                for fact_id in dict.fromkeys(closes):
                    if not await self._close_fact(
                        conn, fact_id, new_fact.ingested_at, new_fact.id
                    ):
                        raise FactNotOpenError(
                            f"fact {fact_id} is missing or already closed"
                        )
        except IntegrityError as exc:
            raise FactAlreadyExistsError(
                f"fact {new_fact.id} is already stored"
            ) from exc

    async def get_fact(self, fact_id: UUID) -> Fact | None:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                text(f"SELECT * FROM {self._q}.facts WHERE id = :id"),
                {"id": fact_id},
            )
            row = result.first()
        return _row_to_fact(row) if row is not None else None

    async def get_visible_fact(
        self,
        fact_id: UUID,
        *,
        acl_subject: str | None = None,
        allowed_acls: list[str] | None = None,
    ) -> Fact | None:
        sql = f"""
            SELECT f.*
            FROM {self._q}.facts f
            JOIN {self._q}.entities s ON s.id = f.subject_id
            JOIN {self._q}.entities o ON o.id = f.object_id
            WHERE f.id = :id
              AND {self._acl_clause("f.acl_ref")}
              AND {self._acl_clause("s.acl_ref")}
              AND {self._acl_clause("o.acl_ref")}
        """
        params = {"id": fact_id, **_acl_params(acl_subject, allowed_acls)}
        async with self._engine.connect() as conn:
            result = await conn.execute(text(sql), params)
            row = result.first()
        return _row_to_fact(row) if row is not None else None

    async def _visible_corpus(
        self,
        *,
        as_of: datetime | None,
        acl_subject: str | None,
        allowed_acls: list[str] | None,
    ) -> list[tuple[Fact, list[str]]]:
        sql = f"""
            SELECT f.*,
                   s.type AS subject_type,
                   s.canonical_name AS subject_name,
                   s.aliases AS subject_aliases,
                   o.type AS object_type,
                   o.canonical_name AS object_name,
                   o.aliases AS object_aliases
            FROM {self._q}.facts f
            JOIN {self._q}.entities s ON s.id = f.subject_id
            JOIN {self._q}.entities o ON o.id = f.object_id
            WHERE {self._visible_fact_clause()}
        """
        params = {
            "as_of": as_of,
            **_acl_params(acl_subject, allowed_acls),
        }
        async with self._engine.connect() as conn:
            result = await conn.execute(text(sql), params)
            rows = result.fetchall()
        corpus: list[tuple[Fact, list[str]]] = []
        for row in rows:
            mapping = row._mapping
            fact = _row_to_fact(row)
            fields = [fact.subject_id, fact.predicate, fact.object_id]
            if mapping["subject_type"] is not None:
                if mapping["subject_name"]:
                    fields.append(mapping["subject_name"])
                fields.extend(_json_list(mapping["subject_aliases"]))
            if mapping["object_type"] is not None:
                if mapping["object_name"]:
                    fields.append(mapping["object_name"])
                fields.extend(_json_list(mapping["object_aliases"]))
            corpus.append((fact, [field for field in fields if field]))
        return corpus

    async def search(
        self,
        query: str,
        *,
        as_of: datetime | None = None,
        k: int = 10,
        acl_subject: str | None = None,
        allowed_acls: list[str] | None = None,
        mode: SearchMode = "substring",
    ) -> list[Fact]:
        corpus = await self._visible_corpus(
            as_of=as_of, acl_subject=acl_subject, allowed_acls=allowed_acls
        )
        if mode == "lexical":
            by_id = {str(fact.id): fact for fact, _ in corpus}
            order = {str(fact.id): _read_order(fact) for fact, _ in corpus}
            ranked = rank_bm25(query, ((str(fact.id), fields) for fact, fields in corpus))
            ranked.sort(key=lambda pair: (-pair[0], *order[pair[1]]))
            return [by_id[fact_id] for _, fact_id in ranked[:k]]
        if mode != "substring":
            raise ValueError(f"unknown search mode: {mode!r}")

        needle = query.lower()
        matches: list[tuple[float, Fact]] = []
        for fact, fields in corpus:
            lowered = [field.lower() for field in fields]
            hay = " ".join(lowered)
            if needle in hay:
                score = 1.0 if needle in lowered else 0.5 + (len(needle) / max(len(hay), 1)) * 0.5
                matches.append((score, fact))
        matches.sort(key=lambda pair: (-pair[0], *_read_order(pair[1])))
        return [fact for _, fact in matches[:k]]

    async def search_entities(
        self,
        query: str,
        *,
        as_of: datetime | None = None,
        k: int = 10,
        acl_subject: str | None = None,
        allowed_acls: list[str] | None = None,
    ) -> list[StoredEntity]:
        needle = query.lower()
        sql = f"""
            SELECT e.*
            FROM {self._q}.entities e
            WHERE {self._acl_clause("e.acl_ref")}
              AND (
                    lower(e.id) LIKE :pattern ESCAPE '\\'
                    OR lower(coalesce(e.canonical_name, '')) LIKE :pattern ESCAPE '\\'
                    OR EXISTS (
                        SELECT 1
                        FROM jsonb_array_elements_text(e.aliases) AS alias(value)
                        WHERE lower(alias.value) LIKE :pattern ESCAPE '\\'
                    )
              )
              AND EXISTS (
                    SELECT 1
                    FROM {self._q}.facts f
                    JOIN {self._q}.entities s ON s.id = f.subject_id
                    JOIN {self._q}.entities o ON o.id = f.object_id
                    WHERE (f.subject_id = e.id OR f.object_id = e.id)
                      AND {self._visible_fact_clause()}
              )
        """
        params = {
            "pattern": f"%{escape_like_pattern(needle)}%",
            "as_of": as_of,
            **_acl_params(acl_subject, allowed_acls),
        }
        async with self._engine.connect() as conn:
            result = await conn.execute(text(sql), params)
            rows = result.fetchall()
        ranked: list[tuple[int, str, StoredEntity]] = []
        for row in rows:
            entity = _row_to_entity(row)
            names = [entity.id, entity.canonical_name or "", *entity.aliases]
            lowered = [name.lower() for name in names if name]
            rank = 0 if needle in lowered else 1
            ranked.append((rank, entity.id, entity))
        ranked.sort(key=lambda item: (item[0], item[1]))
        return [entity for _, _, entity in ranked[:k]]

    async def traverse(
        self,
        start: str,
        *,
        relation: str | None = None,
        direction: Literal["out", "in", "both"] = "out",
        depth: int = 2,
        as_of: datetime | None = None,
        acl_subject: str | None = None,
        allowed_acls: list[str] | None = None,
    ) -> Iterable[Fact]:
        depth = max(1, min(depth, _MAX_TRAVERSAL_DEPTH))
        async with self._engine.connect() as conn:
            exists = await conn.execute(
                text(f"SELECT 1 FROM {self._q}.entities WHERE id = :id"),
                {"id": start},
            )
            if exists.first() is None:
                return []

            collected: dict[UUID, Fact] = {}
            seen = {start}
            frontier = [start]
            hop_sql = self._hop_sql(direction)
            for _ in range(depth):
                result = await conn.execute(
                    text(hop_sql),
                    {
                        "frontier": frontier,
                        "as_of": as_of,
                        "relation": relation,
                        **_acl_params(acl_subject, allowed_acls),
                    },
                )
                next_frontier: list[str] = []
                frontier_set = set(frontier)
                for row in result.fetchall():
                    fact = _row_to_fact(row)
                    collected.setdefault(fact.id, fact)
                    if direction == "out":
                        neighbour = fact.object_id
                    elif direction == "in":
                        neighbour = fact.subject_id
                    elif fact.subject_id in frontier_set:
                        neighbour = fact.object_id
                    else:
                        neighbour = fact.subject_id
                    if neighbour not in seen:
                        seen.add(neighbour)
                        next_frontier.append(neighbour)
                frontier = next_frontier
                if not frontier:
                    break
        return sorted(collected.values(), key=_read_order)

    def _hop_sql(self, direction: Literal["out", "in", "both"]) -> str:
        if direction == "out":
            frontier_pred = "f.subject_id = ANY(:frontier)"
        elif direction == "in":
            frontier_pred = "f.object_id = ANY(:frontier)"
        else:
            frontier_pred = "(f.subject_id = ANY(:frontier) OR f.object_id = ANY(:frontier))"
        return f"""
            SELECT f.*
            FROM {self._q}.facts f
            JOIN {self._q}.entities s ON s.id = f.subject_id
            JOIN {self._q}.entities o ON o.id = f.object_id
            WHERE {frontier_pred}
              AND {self._visible_fact_clause()}
              AND (CAST(:relation AS text) IS NULL OR f.predicate = :relation)
        """

    async def facts_for_entity(
        self,
        entity_id: str,
        *,
        as_of: datetime | None = None,
        acl_subject: str | None = None,
        allowed_acls: list[str] | None = None,
    ) -> list[Fact]:
        sql = f"""
            SELECT f.*
            FROM {self._q}.facts f
            JOIN {self._q}.entities s ON s.id = f.subject_id
            JOIN {self._q}.entities o ON o.id = f.object_id
            WHERE (f.subject_id = :entity_id OR f.object_id = :entity_id)
              AND {self._visible_fact_clause()}
        """
        params = {
            "entity_id": entity_id,
            "as_of": as_of,
            **_acl_params(acl_subject, allowed_acls),
        }
        async with self._engine.connect() as conn:
            result = await conn.execute(text(sql), params)
            rows = result.fetchall()
        return [_row_to_fact(row) for row in rows]

    async def entity_acl(self, entity_id: str) -> str | None:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                text(f"SELECT acl_ref FROM {self._q}.entities WHERE id = :id"),
                {"id": entity_id},
            )
            row = result.first()
        if row is None:
            return None
        acl = row[0]
        return acl if isinstance(acl, str) else None

    async def source_has_other_acl(
        self,
        source_id: str,
        *,
        acl_ref: str | None,
    ) -> bool:
        sql = f"""
            SELECT EXISTS (
                SELECT 1 FROM {self._q}.facts
                WHERE prov_source_id = :source_id
                  AND (
                        (CAST(:acl_ref AS text) IS NULL AND acl_ref IS NOT NULL)
                        OR (
                            CAST(:acl_ref AS text) IS NOT NULL
                            AND (acl_ref IS NULL OR acl_ref <> :acl_ref)
                        )
                  )
            )
        """
        async with self._engine.connect() as conn:
            result = await conn.execute(text(sql), {"source_id": source_id, "acl_ref": acl_ref})
            row = result.first()
        return bool(row and row[0])

    async def entities_for_source(
        self,
        source_id: str,
        *,
        acl_ref: str | None = None,
    ) -> list[StoredEntity]:
        sql = f"""
            SELECT DISTINCT e.*
            FROM {self._q}.entities e
            JOIN {self._q}.facts f
              ON e.id = f.subject_id OR e.id = f.object_id
            WHERE f.prov_source_id = :source_id
              AND (
                    (CAST(:acl_ref AS text) IS NULL AND f.acl_ref IS NULL)
                    OR f.acl_ref = :acl_ref
              )
            ORDER BY e.id
        """
        async with self._engine.connect() as conn:
            result = await conn.execute(
                text(sql), {"source_id": source_id, "acl_ref": acl_ref}
            )
            rows = result.fetchall()
        return [_row_to_entity(row) for row in rows]

    async def scan(
        self,
        *,
        as_of: datetime | None = None,
        include_closed: bool = False,
        acl_subject: str | None = None,
        allowed_acls: list[str] | None = None,
        include_all_acls: bool = False,
    ) -> GraphScan:
        if include_closed and as_of is not None:
            raise ValueError("include_closed cannot be combined with as_of")

        fact_sql = f"""
            SELECT f.*
            FROM {self._q}.facts f
            JOIN {self._q}.entities s ON s.id = f.subject_id
            JOIN {self._q}.entities o ON o.id = f.object_id
            WHERE (
                    :include_closed
                    OR {self._alive_clause("f")}
                  )
              AND (
                    :include_all_acls
                    OR (
                        {self._acl_clause("f.acl_ref")}
                        AND {self._acl_clause("s.acl_ref")}
                        AND {self._acl_clause("o.acl_ref")}
                    )
                  )
        """
        entity_sql = f"""
            SELECT *
            FROM {self._q}.entities e
            WHERE :include_all_acls OR {self._acl_clause("e.acl_ref")}
        """
        merge_sql = f"SELECT * FROM {self._q}.merges"
        params = {
            "as_of": as_of,
            "include_closed": include_closed,
            "include_all_acls": include_all_acls,
            **_acl_params(acl_subject, allowed_acls),
        }
        async with self._engine.connect() as conn:
            fact_rows = (await conn.execute(text(fact_sql), params)).fetchall()
            entity_rows = (await conn.execute(text(entity_sql), params)).fetchall()
            merge_rows = (await conn.execute(text(merge_sql))).fetchall()

        facts = [_row_to_fact(row) for row in fact_rows]
        visible_entities = {row._mapping["id"]: _row_to_entity(row) for row in entity_rows}
        named = {fact.subject_id for fact in facts} | {fact.object_id for fact in facts}

        merge_allowed = (
            set(allowed_acls)
            if allowed_acls is not None
            else ({acl_subject} if acl_subject is not None else set())
        )
        merges: list[MergeRecord] = []
        seen_merges: set[tuple[str, str, str]] = set()
        entity_acl = {eid: entity.acl_ref for eid, entity in visible_entities.items()}

        async def _acl_of(entity_id: str) -> str | None:
            if entity_id in entity_acl:
                return entity_acl[entity_id]
            return await self.entity_acl(entity_id)

        for row in merge_rows:
            mapping = row._mapping
            record = MergeRecord(
                canonical_id=mapping["canonical_id"],
                merged_ids=_json_list(mapping["merged_ids"]),
                resolver_id=mapping["resolver_id"],
                resolver_version=mapping["resolver_version"],
                resolved_at=_as_datetime(mapping["resolved_at"]) or mapping["resolved_at"],
                reason=mapping["reason"] or "",
            )
            dedupe_key = (
                record.canonical_id,
                record.resolver_id,
                record.resolved_at.isoformat(),
            )
            if dedupe_key in seen_merges:
                continue
            seen_merges.add(dedupe_key)
            if as_of is not None and record.resolved_at > as_of:
                continue
            if not include_all_acls:
                endpoints = [record.canonical_id, *record.merged_ids]
                visible = True
                for endpoint in endpoints:
                    acl = await _acl_of(endpoint)
                    if acl is not None and acl not in merge_allowed:
                        visible = False
                        break
                if not visible:
                    continue
            merges.append(record)
            named.add(record.canonical_id)
            named.update(record.merged_ids)

        exported: list[StoredEntity] = []
        for entity_id, entity in visible_entities.items():
            if include_all_acls or entity.type is not None or entity_id in named:
                exported.append(entity)
        for entity_id in named:
            if entity_id not in visible_entities:
                # Merge endpoints that were never upserted still appear as
                # minimal nodes, matching the other backends.
                exported.append(StoredEntity(id=entity_id))

        return GraphScan(
            entities=sorted(exported, key=lambda entity: entity.id),
            facts=sorted(facts, key=lambda fact: str(fact.id)),
            merges=sorted(
                merges,
                key=lambda record: (
                    record.canonical_id,
                    tuple(record.merged_ids),
                    record.resolver_id,
                    record.resolved_at.isoformat(),
                ),
            ),
        )

    async def record_merge(self, record: MergeRecord) -> None:
        normalized_merged = [m for m in record.merged_ids if m != record.canonical_id]
        if not normalized_merged:
            return
        merged_ids_json = json.dumps(normalized_merged)
        async with self._engine.begin() as conn:
            await self._ensure_endpoint(conn, record.canonical_id)
            for merged_id in normalized_merged:
                await self._ensure_endpoint(conn, merged_id)
                await conn.execute(
                    text(
                        f"""
                        INSERT INTO {self._q}.merges (
                            canonical_id, merged_id, resolver_id,
                            resolver_version, resolved_at, reason, merged_ids
                        ) VALUES (
                            :canonical_id, :merged_id, :resolver_id,
                            :resolver_version, :resolved_at, :reason,
                            CAST(:merged_ids AS jsonb)
                        )
                        ON CONFLICT (canonical_id, merged_id, resolver_id)
                        DO UPDATE SET
                            resolver_version = EXCLUDED.resolver_version,
                            resolved_at = EXCLUDED.resolved_at,
                            reason = EXCLUDED.reason,
                            merged_ids = EXCLUDED.merged_ids
                        """
                    ),
                    {
                        "canonical_id": record.canonical_id,
                        "merged_id": merged_id,
                        "resolver_id": record.resolver_id,
                        "resolver_version": record.resolver_version,
                        "resolved_at": record.resolved_at,
                        "reason": record.reason,
                        "merged_ids": merged_ids_json,
                    },
                )

    async def merges_for_entity(
        self,
        entity_id: str,
        *,
        allowed_acls: list[str] | None = None,
    ) -> list[MergeRecord]:
        sql = f"""
            SELECT DISTINCT canonical_id, resolver_id, resolver_version,
                            resolved_at, reason, merged_ids
            FROM {self._q}.merges
            WHERE canonical_id = :entity_id OR merged_id = :entity_id
        """
        async with self._engine.connect() as conn:
            rows = (await conn.execute(text(sql), {"entity_id": entity_id})).fetchall()
        allowed_set = set(allowed_acls) if allowed_acls is not None else None
        hits: list[MergeRecord] = []
        seen: set[tuple[str, str, str]] = set()
        for row in rows:
            mapping = row._mapping
            record = MergeRecord(
                canonical_id=mapping["canonical_id"],
                merged_ids=_json_list(mapping["merged_ids"]),
                resolver_id=mapping["resolver_id"],
                resolver_version=mapping["resolver_version"],
                resolved_at=_as_datetime(mapping["resolved_at"]) or mapping["resolved_at"],
                reason=mapping["reason"] or "",
            )
            dedupe_key = (
                record.canonical_id,
                record.resolver_id,
                record.resolved_at.isoformat(),
            )
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            if allowed_set is not None:
                endpoints = [record.canonical_id, *record.merged_ids]
                visible = True
                for endpoint in endpoints:
                    acl = await self.entity_acl(endpoint)
                    if acl is not None and acl not in allowed_set:
                        visible = False
                        break
                if not visible:
                    continue
            hits.append(record)
        return hits

    async def get_source_record(
        self, source_id: str, *, acl_ref: str | None
    ) -> SourceRecord | None:
        sql = f"""
            SELECT source_id, acl_ref
            FROM {self._q}.sources
            WHERE source_id = :source_id
              AND acl_key = COALESCE(:acl_ref, '')
        """
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(text(sql), {"source_id": source_id, "acl_ref": acl_ref})
            ).first()
        if row is None:
            return None
        stored_acl = row[1]
        if stored_acl != acl_ref:
            raise SourceAclConflictError("Stored source identity or ACL metadata is invalid")
        return SourceRecord(source_id, stored_acl)

    async def register_source(self, record: SourceRecord) -> None:
        if not record.source_id.strip():
            raise ValueError("source_id must not be empty")
        if record.acl_ref is not None and not record.acl_ref.strip():
            raise ValueError("acl_ref must not be empty")
        self._reject_missing_acl(record.acl_ref, what="source registration")
        sql = f"""
            INSERT INTO {self._q}.sources (source_id, acl_ref)
            VALUES (:source_id, :acl_ref)
            ON CONFLICT (source_id, acl_key) DO NOTHING
        """
        async with self._engine.begin() as conn:
            await conn.execute(
                text(sql),
                {"source_id": record.source_id, "acl_ref": record.acl_ref},
            )

    async def provenance_sources(self) -> set[SourceRecord]:
        sql = f"""
            SELECT prov_source_id AS source_id, acl_ref FROM {self._q}.facts
            UNION
            SELECT source_id, acl_ref FROM {self._q}.candidates
        """
        async with self._engine.connect() as conn:
            rows = (await conn.execute(text(sql))).fetchall()
        return {SourceRecord(row[0], row[1]) for row in rows}

    async def add_candidates(self, candidates: list[RejectedCandidate]) -> int:
        if not candidates:
            return 0
        for candidate in candidates:
            self._reject_missing_acl(candidate.acl_ref, what="candidate write")
        added = 0
        sql = f"""
            INSERT INTO {self._q}.candidates (
                logical_id, stored_id, source_id, source_key, acl_ref, payload
            ) VALUES (
                :logical_id, :stored_id, :source_id, :source_key, :acl_ref,
                CAST(:payload AS jsonb)
            )
            ON CONFLICT (logical_id) DO NOTHING
        """
        async with self._engine.begin() as conn:
            for candidate in candidates:
                validated = RejectedCandidate.model_validate(candidate.model_dump())
                logical_id = candidate_storage_id(validated)
                result = await conn.execute(
                    text(sql),
                    {
                        "logical_id": logical_id,
                        "stored_id": logical_id,
                        "source_id": validated.provenance.source_id,
                        "source_key": candidate_source_key(validated.provenance.source_id),
                        "acl_ref": validated.acl_ref,
                        "payload": validated.model_dump_json(),
                    },
                )
                added += result.rowcount or 0
        return added

    async def list_candidates(
        self,
        *,
        allowed_acls: list[str],
        include_public: bool = False,
        limit: int = 100,
        after: str | None = None,
    ) -> list[RejectedCandidate]:
        records = await self.list_candidate_records(
            allowed_acls=allowed_acls,
            include_public=include_public,
            limit=limit,
            after=after,
        )
        return [record.candidate for record in records]

    async def list_candidate_records(
        self,
        *,
        allowed_acls: list[str],
        include_public: bool = False,
        limit: int = 100,
        after: str | None = None,
    ) -> list[StoredCandidate]:
        if isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be positive")
        position = decode_candidate_cursor(after) if after is not None else None
        after_source, after_id = position if position is not None else ("", "")
        after_key = candidate_source_key(after_source) if position is not None else ""
        sql = f"""
            SELECT stored_id, payload
            FROM {self._q}.candidates
            WHERE (
                    (acl_ref IS NOT NULL AND acl_ref = ANY(:allowed_acls))
                    OR (acl_ref IS NULL AND :include_public)
                  )
              AND (
                    NOT :has_cursor
                    OR source_key > :after_key
                    OR (source_key = :after_key AND logical_id > :after_id)
                  )
            ORDER BY source_key, logical_id
            LIMIT :limit
        """
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(sql),
                    {
                        "allowed_acls": list(allowed_acls),
                        "include_public": include_public,
                        "has_cursor": position is not None,
                        "after_key": after_key,
                        "after_id": after_id,
                        "limit": limit,
                    },
                )
            ).fetchall()
        records: list[StoredCandidate] = []
        for row in rows:
            payload = row[1]
            if not isinstance(payload, str):
                payload = json.dumps(payload)
            records.append(
                StoredCandidate(
                    candidate=RejectedCandidate.model_validate_json(payload),
                    stored_id=row[0],
                )
            )
        return records

    async def close(self) -> None:
        await self._engine.dispose()
