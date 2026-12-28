"""Neo4j GraphStore — the production storage backend for M1+.

Cypher patterns follow `docs/design/m1.md`:

- Entities are `(:Entity)` nodes keyed on `id`. `type` is stored as a
  property in M1.b; upgrading to additive labels (`:Entity:Person`) is
  a follow-up once the ontology whitelist is enforced (label creation
  from user input is a small attack surface we're deliberately avoiding
  until the whitelist is a hard check).
- Facts are `[:RELATES]` edges with `predicate` as a property so the
  schema stays stable as the ontology evolves. Fact metadata
  (provenance, bitemporal, ACL) lives on the edge.
- Bitemporal filters use `t_valid` / `t_invalid`; the composite index
  makes this the hot path.
- Traversal enforces permissions via `ALL(rel IN rels WHERE ...)`, so
  forbidden edges prune paths at query time and target nodes never
  materialize — no existence leak.
- Corrections are supersession, never in-place mutation.

Indexes and constraints are created idempotently on `initialize()`.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import structlog
from neo4j import AsyncDriver, AsyncGraphDatabase
from neo4j.time import DateTime as Neo4jDateTime

from ontos.extraction.base import RejectedCandidate
from ontos.resolver.base import MergeRecord
from ontos.runtime.models import Confidence, Entity, Fact, Provenance
from ontos.storage.base import (
    CrossAclUpsertError,
    FactAlreadyExistsError,
    FactNotOpenError,
    StoredCandidate,
)
from ontos.storage.lexical import SearchMode, rank_bm25
from ontos.storage.models import GraphScan, StoredEntity
from ontos.storage.sources import SourceAclConflictError, SourceRecord

log = structlog.get_logger(__name__)

# Cap traversal depth at the store boundary so a malformed caller can't
# ask Neo4j for a billion-hop expansion. Callers may still cap lower.
_MAX_TRAVERSAL_DEPTH = 10


async def _create_fact_tx(tx: Any, fact: Fact) -> None:
    # No relationship uniqueness constraint: creating one fails at boot on
    # databases that already hold duplicates. The check and the CREATE share
    # a transaction instead.
    result = await tx.run(
        """
        OPTIONAL MATCH ()-[existing:RELATES {fact_id: $fact_id}]->()
        WITH count(existing) AS duplicates
        WHERE duplicates = 0
        MERGE (a:Entity {id: $subject_id})
          ON CREATE SET a.canonical_name = $subject_id
        MERGE (b:Entity {id: $object_id})
          ON CREATE SET b.canonical_name = $object_id
        CREATE (a)-[r:RELATES $props]->(b)
        RETURN count(r) AS created
        """,
        fact_id=str(fact.id),
        subject_id=fact.subject_id,
        object_id=fact.object_id,
        props=_fact_to_edge_props(fact),
    )
    record = await result.single()
    if record is None or record["created"] == 0:
        raise FactAlreadyExistsError(f"fact {fact.id} is already stored")


async def _close_fact_tx(
    tx: Any, fact_id: UUID, t_invalid: datetime, superseded_by: UUID | None
) -> bool:
    """Close the fact if it is open; False if it is missing or already closed."""
    result = await tx.run(
        """
        MATCH ()-[r:RELATES {fact_id: $fact_id}]->()
        WHERE r.t_invalid IS NULL
        SET r.t_invalid = $t_invalid,
            r.superseded_by = $superseded_by
        RETURN count(r) AS closed
        """,
        fact_id=str(fact_id),
        t_invalid=t_invalid,
        superseded_by=str(superseded_by) if superseded_by else None,
    )
    record = await result.single()
    return record is not None and record["closed"] > 0


def _fact_to_edge_props(fact: Fact) -> dict[str, Any]:
    """Flatten a Fact into the property bag we persist on the edge."""
    return {
        "fact_id": str(fact.id),
        "predicate": fact.predicate,
        "t_valid": fact.t_valid,
        "t_invalid": fact.t_invalid,
        "ingested_at": fact.ingested_at,
        "superseded_by": str(fact.superseded_by) if fact.superseded_by else None,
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
    }


def _stored_entity_from_props(entity_id: str, props: dict[str, Any]) -> StoredEntity:
    properties_raw = props.get("properties")
    properties: dict[str, str] = {}
    if isinstance(properties_raw, str):
        with contextlib.suppress(json.JSONDecodeError):
            properties = json.loads(properties_raw)
    return StoredEntity(
        id=entity_id,
        type=props.get("type"),
        canonical_name=props.get("canonical_name"),
        aliases=list(props.get("aliases") or []),
        properties=properties,
        provenance_source_id=props.get("provenance_source_id"),
        provenance_extractor_id=props.get("provenance_extractor_id"),
        acl_ref=props.get("acl_ref"),
    )


def _edge_props_to_fact(subject_id: str, object_id: str, props: dict[str, Any]) -> Fact:
    """Reconstruct a Fact from the edge props Neo4j returned."""
    return Fact(
        id=UUID(props["fact_id"]),
        subject_id=subject_id,
        object_id=object_id,
        predicate=props["predicate"],
        provenance=Provenance(
            source_id=props["prov_source_id"],
            extractor_id=props["prov_extractor_id"],
            extractor_version=props["prov_extractor_version"],
            # #34: back-compat — pre-#34 edges have no ontology props;
            # default to "" so legacy facts load with the sentinel the
            # MigrationRegistry treats as "unstamped".
            ontology_id=props.get("prov_ontology_id", "") or "",
            ontology_version=props.get("prov_ontology_version", "") or "",
            confidence=Confidence(props["prov_confidence"]),
            confidence_score=props["prov_confidence_score"],
            mapped_from_predicate=props.get("prov_mapped_from_predicate"),
            doc_id=props.get("prov_doc_id"),
            chunk_id=props.get("prov_chunk_id"),
        ),
        t_valid=_to_python_datetime(props["t_valid"]),
        t_invalid=_to_python_datetime(props.get("t_invalid")),
        ingested_at=_to_python_datetime(props["ingested_at"]),
        superseded_by=UUID(props["superseded_by"]) if props.get("superseded_by") else None,
        acl_ref=props.get("acl_ref"),
    )


def _to_python_datetime(value: Any) -> Any:
    """Neo4j returns its own DateTime type; convert to stdlib for Pydantic."""
    if value is None:
        return None
    if isinstance(value, Neo4jDateTime):
        return value.to_native()
    return value


# Facts the caller may see at `$as_of`: alive, own ACL allowed, and both
# endpoint entities visible (same rule as scan()). Shared by every search
# mode so their visibility can never diverge.
_VISIBLE_FACTS_CYPHER = """
        MATCH (a:Entity)-[r:RELATES]->(b:Entity)
        WHERE
            (
                ($as_of IS NULL AND r.t_invalid IS NULL)
                OR (
                    $as_of IS NOT NULL
                    AND r.t_valid <= $as_of
                    AND (r.t_invalid IS NULL OR r.t_invalid > $as_of)
                )
            )
            AND (
                r.acl_ref IS NULL
                OR ($allowed_acls IS NOT NULL AND r.acl_ref IN $allowed_acls)
                OR ($allowed_acls IS NULL AND $acl_subject IS NOT NULL
                    AND r.acl_ref = $acl_subject)
            )
            // A visible fact must not expose an endpoint entity the caller
            // can't see; same rule as scan().
            AND (a.acl_ref IS NULL
             OR ($allowed_acls IS NOT NULL AND a.acl_ref IN $allowed_acls)
             OR ($allowed_acls IS NULL AND $acl_subject IS NOT NULL
                 AND a.acl_ref = $acl_subject))
            AND (b.acl_ref IS NULL
             OR ($allowed_acls IS NOT NULL AND b.acl_ref IN $allowed_acls)
             OR ($allowed_acls IS NULL AND $acl_subject IS NOT NULL
                 AND b.acl_ref = $acl_subject))
"""


class Neo4jStore:
    """`GraphStore` against Neo4j. Requires Neo4j 5.x for its datetime types
    and its native support for parameterized variable-length paths."""

    def __init__(
        self,
        driver: AsyncDriver,
        *,
        database: str = "neo4j",
    ) -> None:
        self._driver = driver
        self._database = database

    @classmethod
    def from_uri(
        cls,
        uri: str,
        *,
        auth: tuple[str, str],
        database: str = "neo4j",
    ) -> Neo4jStore:
        driver = AsyncGraphDatabase.driver(uri, auth=auth)
        return cls(driver, database=database)

    async def initialize(self) -> None:
        """Create indexes idempotently. Safe to call on every boot."""
        statements = [
            "CREATE INDEX entity_id_idx IF NOT EXISTS FOR (n:Entity) ON (n.id)",
            "CREATE CONSTRAINT ingested_source_identity IF NOT EXISTS "
            "FOR (s:IngestedSource) REQUIRE s.identity IS UNIQUE",
            "CREATE CONSTRAINT rejected_candidate_id IF NOT EXISTS "
            "FOR (n:RejectedCandidate) REQUIRE n.id IS UNIQUE",
            "CREATE CONSTRAINT rejected_candidate_logical_id IF NOT EXISTS "
            "FOR (n:RejectedCandidate) REQUIRE n.logical_id IS UNIQUE",
            "CREATE INDEX rejected_candidate_acl IF NOT EXISTS "
            "FOR (n:RejectedCandidate) ON (n.acl_ref)",
            # Inspection pages ORDER BY (source_key, logical_id).
            "CREATE INDEX rejected_candidate_order IF NOT EXISTS "
            "FOR (n:RejectedCandidate) ON (n.source_key, n.logical_id)",
            # #38: type-filtered reads (e.g. #32's export "all Person nodes")
            # stay O(matching-nodes) on 10k+ node graphs with this index.
            "CREATE INDEX entity_type_idx IF NOT EXISTS FOR (n:Entity) ON (n.type)",
            "CREATE INDEX fact_id_idx IF NOT EXISTS FOR ()-[r:RELATES]-() ON (r.fact_id)",
            "CREATE INDEX fact_predicate_idx IF NOT EXISTS FOR ()-[r:RELATES]-() ON (r.predicate)",
            "CREATE INDEX fact_source_idx IF NOT EXISTS "
            "FOR ()-[r:RELATES]-() ON (r.prov_source_id)",
            "CREATE INDEX fact_validity_idx IF NOT EXISTS "
            "FOR ()-[r:RELATES]-() ON (r.t_valid, r.t_invalid)",
            # #46: audit queries on the merge trail scan by resolver +
            # time. [:MERGED_WITH] is a different edge type from facts;
            # separate index keeps merge audit and fact traversal
            # performance decoupled.
            "CREATE INDEX merge_record_idx IF NOT EXISTS "
            "FOR ()-[r:MERGED_WITH]-() ON (r.resolver_id, r.resolved_at)",
        ]
        async with self._driver.session(database=self._database) as session:
            for stmt in statements:
                await session.run(stmt)

        from ontos.storage.base import candidate_source_key, candidate_storage_id

        async def _migrate_candidates(tx: Any) -> None:
            # Read and update candidates in one transaction.
            # Historical IDs and payloads must never be overwritten.
            result = await tx.run(
                """
                MATCH (c:RejectedCandidate)
                WHERE c.source_id IS NULL OR c.logical_id IS NULL OR c.source_key IS NULL
                RETURN c.id AS id,
                       c.source_id AS source_id,
                       c.logical_id AS logical_id,
                       c.source_key AS source_key,
                       c.payload AS payload
                """
            )
            legacy_rows = await result.data()

            # Preflight unmigrated candidates before writing.
            # The database constraint protects against collisions with
            # already-migrated records.
            seen_logical_ids: set[str] = set()
            pending_updates: list[tuple[str, str, str, str]] = []

            for row in legacy_rows:
                candidate = RejectedCandidate.model_validate_json(row["payload"])
                logical_id = candidate_storage_id(candidate)

                if logical_id in seen_logical_ids or (
                    row["logical_id"] is not None and row["logical_id"] != logical_id
                ):
                    raise RuntimeError("candidate logical identity migration collision")

                seen_logical_ids.add(logical_id)

                if (
                    row["source_id"] is None
                    or row["logical_id"] is None
                    or row["source_key"] is None
                ):
                    source_id = candidate.provenance.source_id
                    pending_updates.append(
                        (row["id"], source_id, logical_id, candidate_source_key(source_id))
                    )

            for stored_id, source_id, logical_id, source_key in pending_updates:
                result = await tx.run(
                    """
                    MATCH (c:RejectedCandidate {id: $id})
                    SET c.source_id = coalesce(c.source_id, $source_id),
                        c.logical_id = coalesce(c.logical_id, $logical_id),
                        c.source_key = coalesce(c.source_key, $source_key)
                    """,
                    id=stored_id,
                    source_id=source_id,
                    logical_id=logical_id,
                    source_key=source_key,
                )
                await result.consume()

        from neo4j.exceptions import ConstraintError

        async with self._driver.session(database=self._database) as session:
            try:
                await session.execute_write(_migrate_candidates)
            except ConstraintError:
                # Neo4j constraint messages can contain internal node details.
                # Never include them in candidate migration error messages.
                raise RuntimeError("candidate logical identity migration collision") from None

    async def get_source_record(
        self, source_id: str, *, acl_ref: str | None
    ) -> SourceRecord | None:
        """Privileged lookup by exact source and ACL scope."""
        identity = json.dumps(
            [source_id, acl_ref],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        query = """
            MATCH (s:IngestedSource {identity: $identity})
            RETURN s.source_id AS source_id,
                   s.is_public AS is_public,
                   s.acl_ref AS acl_ref
        """

        async with self._driver.session(database=self._database) as session:
            result = await session.run(query, identity=identity)
            row = await result.single()

        if row is None:
            return None

        stored_acl = row["acl_ref"]
        is_public = row["is_public"]

        if (
            row["source_id"] != source_id
            or not isinstance(is_public, bool)
            or (is_public and stored_acl is not None)
            or (not is_public and (not isinstance(stored_acl, str) or not stored_acl.strip()))
            or stored_acl != acl_ref
        ):
            raise SourceAclConflictError("Stored source identity or ACL metadata is invalid")

        return SourceRecord(source_id, stored_acl)

    async def register_source(self, record: SourceRecord) -> None:
        """Atomically register one exact (source_id, acl_ref) pair."""
        if not record.source_id.strip():
            raise ValueError("source_id must not be empty")

        if record.acl_ref is not None and not record.acl_ref.strip():
            raise ValueError("acl_ref must not be empty")

        identity = json.dumps(
            [record.source_id, record.acl_ref],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        query = """
            MERGE (s:IngestedSource {identity: $identity})
            ON CREATE SET
                s.source_id = $source_id,
                s.is_public = $is_public,
                s.acl_ref = $acl_ref
            WITH s
            WHERE s.source_id = $source_id
              AND s.is_public = $is_public
              AND (
                (s.acl_ref IS NULL AND $acl_ref IS NULL)
                OR s.acl_ref = $acl_ref
              )
            RETURN s.identity AS identity
        """

        async def _register(tx: Any) -> None:
            result = await tx.run(
                query,
                identity=identity,
                source_id=record.source_id,
                acl_ref=record.acl_ref,
                is_public=record.acl_ref is None,
            )
            matched = await result.single()
            if matched is None:
                raise SourceAclConflictError("Stored source identity or ACL metadata is invalid")

        async with self._driver.session(database=self._database) as session:
            await session.execute_write(_register)

    async def provenance_sources(self) -> set[SourceRecord]:
        """Every (source_id, acl_ref) pair on stored facts and candidates."""
        query = """
            MATCH (:Entity)-[r:RELATES]->(:Entity)
            RETURN r.prov_source_id AS source_id, r.acl_ref AS acl_ref
            UNION
            MATCH (c:RejectedCandidate)
            RETURN c.source_id AS source_id, c.acl_ref AS acl_ref
        """
        async with self._driver.session(database=self._database) as session:
            result = await session.run(query)
            rows = await result.data()
        return {SourceRecord(row["source_id"], row["acl_ref"]) for row in rows}

    async def add_candidates(
        self,
        candidates: list[RejectedCandidate],
    ) -> int:
        """Persist untrusted candidates without linking them to the graph.

        Returns how many were new; existing logical ids are left untouched.
        """
        if not candidates:
            return 0

        from ontos.storage.base import candidate_source_key, candidate_storage_id

        rows = [
            {
                "id": candidate_storage_id(candidate),
                "logical_id": candidate_storage_id(candidate),
                "source_id": candidate.provenance.source_id,
                "source_key": candidate_source_key(candidate.provenance.source_id),
                "acl_ref": candidate.acl_ref,
                "payload": candidate.model_dump_json(),
            }
            for candidate in candidates
        ]

        async def _write_batch(tx: Any) -> int:
            result = await tx.run(
                """
                UNWIND $rows AS row
                MERGE (c:RejectedCandidate {logical_id: row.logical_id})
                ON CREATE SET
                    c.id = row.id,
                    c.source_id = row.source_id,
                    c.source_key = row.source_key,
                    c.acl_ref = row.acl_ref,
                    c.payload = row.payload
                """,
                rows=rows,
            )
            summary = await result.consume()
            created: int = summary.counters.nodes_created
            return created

        async with self._driver.session(database=self._database) as session:
            added: int = await session.execute_write(_write_batch)
        return added

    # Candidate records retain historical physical IDs.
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
        """Filter by document ACL before limiting returned candidates.

        Caller must separately enforce ontology_reviewer authorization
        and record an Article-12 audit event.
        """
        if isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be positive")

        from ontos.storage.base import candidate_source_key, decode_candidate_cursor

        position = decode_candidate_cursor(after) if after is not None else None
        after_source, after_id = position if position is not None else ("", "")
        # Page on the ASCII source key: Neo4j's ordering of raw non-BMP
        # strings disagrees with the cursor comparison and skipped rows.
        after_key = candidate_source_key(after_source)

        query = """
        MATCH (c:RejectedCandidate)
        WHERE (
            (c.acl_ref IS NOT NULL AND c.acl_ref IN $allowed_acls)
            OR (c.acl_ref IS NULL AND $include_public)
        )
        AND (
            NOT $has_cursor
            OR c.source_key > $after_key
            OR (c.source_key = $after_key AND c.logical_id > $after_id)
        )
        RETURN c.id AS stored_id, c.payload AS payload
        ORDER BY c.source_key, c.logical_id
        LIMIT $limit
        """

        async with self._driver.session(database=self._database) as session:
            result = await session.run(
                query,
                allowed_acls=list(allowed_acls),
                include_public=include_public,
                limit=limit,
                has_cursor=position is not None,
                after_key=after_key,
                after_id=after_id,
            )
            rows = await result.data()

        return [
            StoredCandidate(
                candidate=RejectedCandidate.model_validate_json(row["payload"]),
                stored_id=row["stored_id"],
            )
            for row in rows
        ]

    async def add_fact(self, fact: Fact) -> None:
        async with self._driver.session(database=self._database) as session:
            await session.execute_write(_create_fact_tx, fact)

    async def supersede(self, new_fact: Fact, closes: Sequence[UUID]) -> None:
        async def _supersede_tx(tx: Any) -> None:
            # Raising inside the transaction function rolls back every write.
            await _create_fact_tx(tx, new_fact)
            for fact_id in dict.fromkeys(closes):
                if not await _close_fact_tx(tx, fact_id, new_fact.ingested_at, new_fact.id):
                    raise FactNotOpenError(f"fact {fact_id} is missing or already closed")

        async with self._driver.session(database=self._database) as session:
            await session.execute_write(_supersede_tx)

    async def upsert_entity(self, entity: Entity, *, acl_ref: str | None = None) -> None:
        # #38: idempotent MERGE on (:Entity {id}). Last-write-wins on
        # type / canonical_name / aliases / properties when the ACL
        # doesn't change. IngestPipeline calls this before add_fact so
        # every fact's subject_id / object_id has a backing typed node.
        #
        # Neo4j property values must be primitives or arrays of
        # primitives. `Entity.properties: dict[str, str]` is a map,
        # which Neo4j rejects as a node property — JSON-encode on
        # write; readers decode via `json.loads(n.properties)`.
        #
        # #48: two-query transaction so the cross-ACL check runs
        # BEFORE any write. If the raise fires, the transaction rolls
        # back and the node's prior attrs stay intact (no partial
        # write). session.execute_write wraps both tx.runs in a
        # single Neo4j transaction so there's no TOCTOU window for
        # another writer.
        properties_json = json.dumps(dict(entity.properties), sort_keys=True)

        async def _upsert_tx(tx: Any) -> str | None:
            # PR #49 review: MERGE + ON MATCH SET acquires the write
            # lock on `n` BEFORE we read its acl_ref. Pre-review the
            # plain OPTIONAL MATCH took no lock, so two concurrent
            # writers could both see prev_acl_ref=None, both pass the
            # check, and the second would overwrite the first's ACL
            # via coalesce($prev_acl_ref=None, $acl_ref) — a race-
            # induced reintroduction of the #48 bug. The _upsert_count
            # bump is a dedicated lock-acquisition write; it also
            # gives operators a per-node upsert counter for free.
            prev_result = await tx.run(
                """
                MERGE (n:Entity {id: $id})
                ON CREATE SET n._upsert_count = 1
                ON MATCH SET n._upsert_count = coalesce(n._upsert_count, 0) + 1
                WITH n, n.type AS prev_type, n.acl_ref AS prev_acl_ref
                RETURN prev_type, prev_acl_ref
                """,
                id=entity.id,
            )
            prev_row = await prev_result.single()
            prev_type: str | None = prev_row["prev_type"] if prev_row else None
            prev_acl_ref: str | None = prev_row["prev_acl_ref"] if prev_row else None

            # #48 cross-ACL check — raise inside the transaction so
            # the whole thing rolls back; nothing writes if the ACL
            # would change on an already-stamped entity.
            if prev_acl_ref is not None and prev_acl_ref != acl_ref:
                raise CrossAclUpsertError(
                    entity_id=entity.id,
                    stored_acl=prev_acl_ref,
                    attempted_acl=acl_ref,
                )

            await tx.run(
                """
                MERGE (n:Entity {id: $id})
                SET n.type = $type,
                    n.canonical_name = $canonical_name,
                    n.aliases = $aliases,
                    n.properties = $properties_json,
                    n.provenance_source_id = $provenance_source_id,
                    n.provenance_extractor_id = $provenance_extractor_id,
                    n.acl_ref = coalesce($prev_acl_ref, $acl_ref)
                """,
                id=entity.id,
                type=entity.type,
                canonical_name=entity.canonical_name,
                aliases=list(entity.aliases),
                properties_json=properties_json,
                provenance_source_id=entity.provenance.source_id,
                provenance_extractor_id=entity.provenance.extractor_id,
                prev_acl_ref=prev_acl_ref,
                acl_ref=acl_ref,
            )
            return prev_type

        try:
            async with self._driver.session(database=self._database) as session:
                prev_type = await session.execute_write(_upsert_tx)
        except CrossAclUpsertError as exc:
            # Also log the structured audit event (parity with
            # NetworkxStore). Compliance operators grep logs rather
            # than parsing exception traces.
            # PR #49 review: do NOT log attempted_canonical_name — it
            # can be restricted attribute content from the attempting
            # doc's ACL scope, and log sinks are typically readable
            # without those ACLs. Ids + ACL refs only.
            log.warning(
                "cross-acl-upsert-rejected",
                entity_id=entity.id,
                stored_acl=exc.stored_acl,
                attempted_acl=exc.attempted_acl,
            )
            raise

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
        async def _tx(tx: Any) -> None:
            if not await _close_fact_tx(tx, fact_id, t_invalid, superseded_by):
                result = await tx.run(
                    "MATCH ()-[r:RELATES {fact_id: $fact_id}]->() RETURN count(r) AS n",
                    fact_id=str(fact_id),
                )
                record = await result.single()
                if record is not None and record["n"] > 0:
                    raise FactNotOpenError(f"fact {fact_id} is already closed")

        async with self._driver.session(database=self._database) as session:
            await session.execute_write(_tx)

    async def get_fact(self, fact_id: UUID) -> Fact | None:
        query = """
        MATCH (a:Entity)-[r:RELATES {fact_id: $fact_id}]->(b:Entity)
        RETURN a.id AS subject_id, b.id AS object_id, properties(r) AS props
        LIMIT 1
        """
        async with self._driver.session(database=self._database) as session:
            result = await session.run(query, fact_id=str(fact_id))
            record = await result.single()
            if record is None:
                return None
            return _edge_props_to_fact(record["subject_id"], record["object_id"], record["props"])

    async def get_visible_fact(
        self,
        fact_id: UUID,
        *,
        acl_subject: str | None = None,
        allowed_acls: list[str] | None = None,
    ) -> Fact | None:
        query = """
        MATCH (a:Entity)-[r:RELATES {fact_id: $fact_id}]->(b:Entity)
        WHERE
            (r.acl_ref IS NULL
             OR ($allowed_acls IS NOT NULL AND r.acl_ref IN $allowed_acls)
             OR ($allowed_acls IS NULL AND $acl_subject IS NOT NULL
                 AND r.acl_ref = $acl_subject))
            // Endpoint entities carry their own ACL (#48 None -> X upgrade).
            AND (a.acl_ref IS NULL
             OR ($allowed_acls IS NOT NULL AND a.acl_ref IN $allowed_acls)
             OR ($allowed_acls IS NULL AND $acl_subject IS NOT NULL
                 AND a.acl_ref = $acl_subject))
            AND (b.acl_ref IS NULL
             OR ($allowed_acls IS NOT NULL AND b.acl_ref IN $allowed_acls)
             OR ($allowed_acls IS NULL AND $acl_subject IS NOT NULL
                 AND b.acl_ref = $acl_subject))
        RETURN a.id AS subject_id, b.id AS object_id, properties(r) AS props
        LIMIT 1
        """
        async with self._driver.session(database=self._database) as session:
            result = await session.run(
                query,
                fact_id=str(fact_id),
                acl_subject=acl_subject,
                allowed_acls=allowed_acls,
            )
            record = await result.single()
            if record is None:
                return None
            return _edge_props_to_fact(record["subject_id"], record["object_id"], record["props"])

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
        if mode == "lexical":
            return await self._search_lexical(
                query,
                as_of=as_of,
                k=k,
                acl_subject=acl_subject,
                allowed_acls=allowed_acls,
            )
        if mode != "substring":
            raise ValueError(f"unknown search mode: {mode!r}")
        # Substring match over ids, predicate, and names/aliases of endpoint
        # entities the caller can see, scored and ordered exactly like
        # NetworkxStore (#82, #102). Endpoints are visible by the WHERE
        # below, so their names are too; only typed (upserted) nodes have
        # names, as `add_fact` sets canonical_name = id on raw nodes.
        cypher = (
            _VISIBLE_FACTS_CYPHER
            + """
        WITH a, r, b,
             [f IN
                 [a.id, r.predicate, b.id]
                 + CASE WHEN a.type IS NULL THEN []
                        ELSE [a.canonical_name] + coalesce(a.aliases, []) END
                 + CASE WHEN b.type IS NULL THEN []
                        ELSE [b.canonical_name] + coalesce(b.aliases, []) END
              WHERE f IS NOT NULL AND f <> "" | toLower(f)] AS lowered
        WITH a, r, b, lowered,
             reduce(hay = head(lowered), f IN tail(lowered) | hay + " " + f) AS hay
        WHERE hay CONTAINS $needle
        WITH a, r, b,
             CASE WHEN $needle IN lowered THEN 1.0
                  ELSE 0.5 + (toFloat(size($needle)) / size(hay)) * 0.5 END AS score
        RETURN a.id AS subject_id, b.id AS object_id, properties(r) AS props
        ORDER BY score DESC, r.ingested_at, r.fact_id
        LIMIT $k
        """
        )
        async with self._driver.session(database=self._database) as session:
            result = await session.run(
                cypher,
                needle=query.lower(),
                as_of=as_of,
                acl_subject=acl_subject,
                allowed_acls=allowed_acls,
                k=k,
            )
            records = await result.data()
        return [_edge_props_to_fact(r["subject_id"], r["object_id"], r["props"]) for r in records]

    async def _search_lexical(
        self,
        query: str,
        *,
        as_of: datetime | None,
        k: int,
        acl_subject: str | None,
        allowed_acls: list[str] | None,
    ) -> list[Fact]:
        # BM25 statistics must come from the caller's visible facts only,
        # so a store-wide Lucene index can't be used (its idf would count
        # forbidden facts). Fetch the visible corpus's text, score in Python
        # with the same code as NetworkxStore, then load the top k.
        corpus_cypher = (
            _VISIBLE_FACTS_CYPHER
            + """
        RETURN r.fact_id AS fact_id, r.ingested_at AS ingested_at,
               [f IN
                   [a.id, r.predicate, b.id]
                   + CASE WHEN a.type IS NULL THEN []
                          ELSE [a.canonical_name] + coalesce(a.aliases, []) END
                   + CASE WHEN b.type IS NULL THEN []
                          ELSE [b.canonical_name] + coalesce(b.aliases, []) END
                WHERE f IS NOT NULL AND f <> ""] AS fields
        """
        )
        params: dict[str, Any] = {
            "as_of": as_of,
            "acl_subject": acl_subject,
            "allowed_acls": allowed_acls,
        }
        async with self._driver.session(database=self._database) as session:
            result = await session.run(corpus_cypher, params)
            rows = await result.data()

        order = {
            row["fact_id"]: (_to_python_datetime(row["ingested_at"]).timestamp(), row["fact_id"])
            for row in rows
        }
        ranked = rank_bm25(query, ((row["fact_id"], row["fields"]) for row in rows))
        ranked.sort(key=lambda pair: (-pair[0], *order[pair[1]]))
        top = [fact_id for _, fact_id in ranked[:k]]
        if not top:
            return []

        # Re-apply visibility: a fact closed or re-scoped since the first
        # read must not be returned.
        fetch_cypher = (
            _VISIBLE_FACTS_CYPHER
            + """
            AND r.fact_id IN $fact_ids
        RETURN a.id AS subject_id, b.id AS object_id, properties(r) AS props
        """
        )
        async with self._driver.session(database=self._database) as session:
            result = await session.run(fetch_cypher, {**params, "fact_ids": top})
            records = await result.data()
        facts = {
            record["props"]["fact_id"]: _edge_props_to_fact(
                record["subject_id"], record["object_id"], record["props"]
            )
            for record in records
        }
        return [facts[fact_id] for fact_id in top if fact_id in facts]

    async def search_entities(
        self,
        query: str,
        *,
        as_of: datetime | None = None,
        k: int = 10,
        acl_subject: str | None = None,
        allowed_acls: list[str] | None = None,
    ) -> list[StoredEntity]:
        cypher = """
        MATCH (n:Entity)
        WHERE
            (n.acl_ref IS NULL
             OR ($allowed_acls IS NOT NULL AND n.acl_ref IN $allowed_acls)
             OR ($allowed_acls IS NULL AND $acl_subject IS NOT NULL
                 AND n.acl_ref = $acl_subject))
            AND (toLower(n.id) CONTAINS $needle
                 OR toLower(coalesce(n.canonical_name, "")) CONTAINS $needle
                 OR any(alias IN coalesce(n.aliases, []) WHERE toLower(alias) CONTAINS $needle))
            // Raw nodes carry no ACL of their own: require a fact the caller
            // can see, or an entity known only via forbidden facts would leak.
            AND EXISTS {
                MATCH (n)-[r:RELATES]-(m:Entity)
                WHERE ((($as_of IS NULL AND r.t_invalid IS NULL)
                        OR ($as_of IS NOT NULL AND r.t_valid <= $as_of
                            AND (r.t_invalid IS NULL OR r.t_invalid > $as_of))))
                  AND (r.acl_ref IS NULL
                       OR ($allowed_acls IS NOT NULL AND r.acl_ref IN $allowed_acls)
                       OR ($allowed_acls IS NULL AND $acl_subject IS NOT NULL
                           AND r.acl_ref = $acl_subject))
                  AND (m.acl_ref IS NULL
                   OR ($allowed_acls IS NOT NULL AND m.acl_ref IN $allowed_acls)
                   OR ($allowed_acls IS NULL AND $acl_subject IS NOT NULL
                       AND m.acl_ref = $acl_subject))
            }
        WITH n,
             CASE WHEN toLower(n.id) = $needle
                    OR toLower(coalesce(n.canonical_name, "")) = $needle
                    OR any(alias IN coalesce(n.aliases, []) WHERE toLower(alias) = $needle)
                  THEN 0 ELSE 1 END AS rank
        RETURN n.id AS id, properties(n) AS props
        ORDER BY rank, n.id
        LIMIT $k
        """
        async with self._driver.session(database=self._database) as session:
            result = await session.run(
                cypher,
                needle=query.lower(),
                as_of=as_of,
                k=k,
                acl_subject=acl_subject,
                allowed_acls=allowed_acls,
            )
            rows = await result.data()
        return [_stored_entity_from_props(row["id"], row["props"]) for row in rows]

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
        patterns = {
            "out": "(n:Entity {id: node_id})-[r:RELATES]->(m:Entity)",
            "in": "(n:Entity {id: node_id})<-[r:RELATES]-(m:Entity)",
            "both": "(n:Entity {id: node_id})-[r:RELATES]-(m:Entity)",
        }
        # One hop per query, breadth-first like NetworkxStore (#104). A
        # variable-length pattern enumerated every path, which is exponential
        # in depth on dense graphs; this visits each relationship once per
        # level. A fact is reachable through some visible path within `depth`
        # hops iff one of its endpoints is reached within `depth - 1`, so the
        # result set is unchanged.
        cypher = f"""
        UNWIND $frontier AS node_id
        MATCH {patterns[direction]}
        WHERE
            (
                ($as_of IS NULL AND r.t_invalid IS NULL)
                OR (
                    $as_of IS NOT NULL
                    AND r.t_valid <= $as_of
                    AND (r.t_invalid IS NULL OR r.t_invalid > $as_of)
                )
            )
            AND (
                r.acl_ref IS NULL
                OR ($allowed_acls IS NOT NULL AND r.acl_ref IN $allowed_acls)
                OR ($allowed_acls IS NULL AND $acl_subject IS NOT NULL
                    AND r.acl_ref = $acl_subject)
            )
            AND ($relation IS NULL OR r.predicate = $relation)
            // Entities carry their own ACL: a hidden node is never traversed
            // into or through.
            AND ALL(node IN [n, m] WHERE (node.acl_ref IS NULL
                 OR ($allowed_acls IS NOT NULL AND node.acl_ref IN $allowed_acls)
                 OR ($allowed_acls IS NULL AND $acl_subject IS NOT NULL
                     AND node.acl_ref = $acl_subject)))
        RETURN DISTINCT startNode(r).id AS subject_id, endNode(r).id AS object_id,
               properties(r) AS props, m.id AS neighbour
        """

        async def _bfs(tx: Any) -> list[Fact]:
            facts: dict[str, Fact] = {}
            seen = {start}
            frontier = [start]
            for _ in range(depth):
                result = await tx.run(
                    cypher,
                    frontier=frontier,
                    as_of=as_of,
                    acl_subject=acl_subject,
                    allowed_acls=allowed_acls,
                    relation=relation,
                )
                next_frontier: list[str] = []
                for row in await result.data():
                    fact_id = row["props"]["fact_id"]
                    if fact_id not in facts:
                        facts[fact_id] = _edge_props_to_fact(
                            row["subject_id"], row["object_id"], row["props"]
                        )
                    if row["neighbour"] not in seen:
                        seen.add(row["neighbour"])
                        next_frontier.append(row["neighbour"])
                frontier = next_frontier
                if not frontier:
                    break
            # Same order as NetworkxStore.traverse (#102).
            return sorted(
                facts.values(), key=lambda fact: (fact.ingested_at.timestamp(), str(fact.id))
            )

        # One read transaction: every level sees the same snapshot.
        async with self._driver.session(database=self._database) as session:
            return await session.execute_read(_bfs)

    async def facts_for_entity(
        self,
        entity_id: str,
        *,
        as_of: datetime | None = None,
        acl_subject: str | None = None,
        allowed_acls: list[str] | None = None,
    ) -> list[Fact]:
        cypher = """
        MATCH (n:Entity {id: $entity_id})-[r:RELATES]-(other:Entity)
        WHERE
            (
                ($as_of IS NULL AND r.t_invalid IS NULL)
                OR (
                    $as_of IS NOT NULL
                    AND r.t_valid <= $as_of
                    AND (r.t_invalid IS NULL OR r.t_invalid > $as_of)
                )
            )
            AND (
                r.acl_ref IS NULL
                OR ($allowed_acls IS NOT NULL AND r.acl_ref IN $allowed_acls)
                OR ($allowed_acls IS NULL AND $acl_subject IS NOT NULL
                    AND r.acl_ref = $acl_subject)
            )
            AND (n.acl_ref IS NULL
             OR ($allowed_acls IS NOT NULL AND n.acl_ref IN $allowed_acls)
             OR ($allowed_acls IS NULL AND $acl_subject IS NOT NULL
                 AND n.acl_ref = $acl_subject))
            AND (other.acl_ref IS NULL
             OR ($allowed_acls IS NOT NULL AND other.acl_ref IN $allowed_acls)
             OR ($allowed_acls IS NULL AND $acl_subject IS NOT NULL
                 AND other.acl_ref = $acl_subject))
        RETURN startNode(r).id AS subject_id,
               endNode(r).id AS object_id,
               properties(r) AS props
        """
        async with self._driver.session(database=self._database) as session:
            result = await session.run(
                cypher,
                entity_id=entity_id,
                as_of=as_of,
                acl_subject=acl_subject,
                allowed_acls=allowed_acls,
            )
            records = await result.data()
        return [_edge_props_to_fact(r["subject_id"], r["object_id"], r["props"]) for r in records]

    async def source_has_other_acl(
        self,
        source_id: str,
        *,
        acl_ref: str | None,
    ) -> bool:
        query = """
        MATCH (:Entity)-[r:RELATES]->(:Entity)
        WHERE r.prov_source_id = $source_id
          // Null-safe: `r.acl_ref = null` is null, and NOT null drops the row.
          AND CASE
              WHEN $acl_ref IS NULL THEN r.acl_ref IS NOT NULL
              ELSE r.acl_ref IS NULL OR r.acl_ref <> $acl_ref
          END
        RETURN count(r) > 0 AS conflict
        """
        async with self._driver.session(database=self._database) as session:
            result = await session.run(query, source_id=source_id, acl_ref=acl_ref)
            row = await result.single()
        return bool(row and row["conflict"])

    async def entities_for_source(
        self,
        source_id: str,
        *,
        acl_ref: str | None = None,
    ) -> list[StoredEntity]:
        """Return raw entity endpoints ever cited by facts from source_id."""
        query = """
        MATCH (s:Entity)-[r:RELATES]->(o:Entity)
        WHERE r.prov_source_id = $source_id
          AND (
              ($acl_ref IS NULL AND r.acl_ref IS NULL)
              OR r.acl_ref = $acl_ref
          )
        WITH collect(DISTINCT s) + collect(DISTINCT o) AS nodes
        UNWIND nodes AS n
        WITH DISTINCT n
        RETURN n.id AS id, properties(n) AS props
        ORDER BY id
        """

        async with self._driver.session(database=self._database) as session:
            result = await session.run(query, source_id=source_id, acl_ref=acl_ref)
            rows = await result.data()

        entities: list[StoredEntity] = []
        for row in rows:
            entities.append(_stored_entity_from_props(row["id"], row["props"]))

        return entities

    async def scan(
        self,
        *,
        as_of: datetime | None = None,
        include_closed: bool = False,
        acl_subject: str | None = None,
        allowed_acls: list[str] | None = None,
        include_all_acls: bool = False,
    ) -> GraphScan:
        """Return an ACL-safe, backend-neutral snapshot for graph export."""

        if include_closed and as_of is not None:
            raise ValueError("include_closed cannot be combined with as_of")

        entity_visibility = """
            (
                $include_all_acls
                OR n.acl_ref IS NULL
                OR ($allowed_acls IS NOT NULL AND n.acl_ref IN $allowed_acls)
                OR (
                    $allowed_acls IS NULL
                    AND $acl_subject IS NOT NULL
                    AND n.acl_ref = $acl_subject
                )
            )
        """

        entity_query = f"""
        MATCH (n:Entity)
        WHERE {entity_visibility}
        RETURN n.id AS id, properties(n) AS props
        """

        fact_query = """
        MATCH (s:Entity)-[r:RELATES]->(o:Entity)
        WHERE
            (
                $include_closed
                OR (
                    $as_of IS NULL
                    AND r.t_invalid IS NULL
                )
                OR (
                    $as_of IS NOT NULL
                    AND r.t_valid <= $as_of
                    AND (r.t_invalid IS NULL OR r.t_invalid > $as_of)
                )
            )
            AND (
                $include_all_acls
                OR r.acl_ref IS NULL
                OR ($allowed_acls IS NOT NULL AND r.acl_ref IN $allowed_acls)
                OR (
                    $allowed_acls IS NULL
                    AND $acl_subject IS NOT NULL
                    AND r.acl_ref = $acl_subject
                )
            )
            AND (
                $include_all_acls
                OR s.acl_ref IS NULL
                OR ($allowed_acls IS NOT NULL AND s.acl_ref IN $allowed_acls)
                OR (
                    $allowed_acls IS NULL
                    AND $acl_subject IS NOT NULL
                    AND s.acl_ref = $acl_subject
                )
            )
            AND (
                $include_all_acls
                OR o.acl_ref IS NULL
                OR ($allowed_acls IS NOT NULL AND o.acl_ref IN $allowed_acls)
                OR (
                    $allowed_acls IS NULL
                    AND $acl_subject IS NOT NULL
                    AND o.acl_ref = $acl_subject
                )
            )
        RETURN s.id AS subject_id,
               o.id AS object_id,
               properties(r) AS props
        """

        merge_query = """
        MATCH (m:Entity)-[r:MERGED_WITH]->(c:Entity)
        WHERE $as_of IS NULL OR r.resolved_at <= $as_of
        WITH c,
             r.resolver_id AS resolver_id,
             r.resolver_version AS resolver_version,
             r.resolved_at AS resolved_at,
             r.reason AS reason,
             collect(m) AS merged_nodes
        WHERE
            (
                $include_all_acls
                OR c.acl_ref IS NULL
                OR ($allowed_acls IS NOT NULL AND c.acl_ref IN $allowed_acls)
                OR (
                    $allowed_acls IS NULL
                    AND $acl_subject IS NOT NULL
                    AND c.acl_ref = $acl_subject
                )
            )
            AND ALL(
                mn IN merged_nodes
                WHERE
                    $include_all_acls
                    OR mn.acl_ref IS NULL
                    OR ($allowed_acls IS NOT NULL AND mn.acl_ref IN $allowed_acls)
                    OR (
                        $allowed_acls IS NULL
                        AND $acl_subject IS NOT NULL
                        AND mn.acl_ref = $acl_subject
                    )
            )
        RETURN c.id AS canonical_id,
               [mn IN merged_nodes | mn.id] AS merged_ids,
               resolver_id,
               resolver_version,
               resolved_at,
               reason
        """

        async with self._driver.session(database=self._database) as session:
            entity_result = await session.run(
                entity_query,
                acl_subject=acl_subject,
                allowed_acls=allowed_acls,
                include_all_acls=include_all_acls,
            )
            entity_rows = await entity_result.data()

            fact_result = await session.run(
                fact_query,
                as_of=as_of,
                include_closed=include_closed,
                acl_subject=acl_subject,
                allowed_acls=allowed_acls,
                include_all_acls=include_all_acls,
            )
            fact_rows = await fact_result.data()

            merge_result = await session.run(
                merge_query,
                as_of=as_of,
                acl_subject=acl_subject,
                allowed_acls=allowed_acls,
                include_all_acls=include_all_acls,
            )
            merge_rows = await merge_result.data()

        facts = [
            _edge_props_to_fact(
                row["subject_id"],
                row["object_id"],
                row["props"],
            )
            for row in fact_rows
        ]

        # #100: `add_fact` MERGEs untyped endpoint nodes. One is exported only
        # alongside a fact or merge record that names it; otherwise an id that
        # appears only in forbidden facts would reveal those facts exist.
        named = {fact.subject_id for fact in facts} | {fact.object_id for fact in facts}
        for row in merge_rows:
            named.add(row["canonical_id"])
            named.update(row["merged_ids"])
        entities = [
            _stored_entity_from_props(row["id"], row["props"])
            for row in entity_rows
            if include_all_acls or row["props"].get("type") is not None or row["id"] in named
        ]

        merges: list[MergeRecord] = []
        for row in merge_rows:
            resolved_at_raw = row["resolved_at"]
            resolved_at = _to_python_datetime(resolved_at_raw)
            merges.append(
                MergeRecord(
                    canonical_id=row["canonical_id"],
                    merged_ids=list(row["merged_ids"]),
                    resolver_id=row["resolver_id"],
                    resolver_version=row["resolver_version"],
                    resolved_at=resolved_at,
                    reason=row["reason"] or "",
                )
            )

        return GraphScan(
            entities=sorted(entities, key=lambda entity: entity.id),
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

    async def entity_acl(self, entity_id: str) -> str | None:
        # PR #49: read-only ACL lookup used by IngestPipeline to
        # pre-check all extracted entities before any write.
        async with self._driver.session(database=self._database) as session:
            result = await session.run(
                "OPTIONAL MATCH (n:Entity {id: $id}) RETURN n.acl_ref AS acl",
                id=entity_id,
            )
            row = await result.single()
        if row is None:
            return None
        acl = row["acl"]
        return acl if isinstance(acl, str) else None

    async def record_merge(self, record: MergeRecord) -> None:
        # #46: materialize MergeRecord as [:MERGED_WITH] edges from each
        # merged_id to the canonical. MERGE on (canonical, merged,
        # resolver_id) gives us the idempotency key the Protocol
        # contract promises; SET overwrites resolved_at + reason on
        # re-assertion (last-write-wins on the audit timestamp).
        #
        # PR #47 review: single UNWIND statement so a mid-loop failure
        # can't leave a partial merge record (edges for B but not C).
        # One transaction, one atomic write per logical MergeRecord.
        query = """
        MERGE (canonical:Entity {id: $canonical_id})
        WITH canonical
        UNWIND $merged_ids AS merged_id_param
        WITH canonical, merged_id_param
        WHERE merged_id_param <> $canonical_id
        MERGE (merged:Entity {id: merged_id_param})
        MERGE (merged)-[r:MERGED_WITH {resolver_id: $resolver_id}]->(canonical)
        SET r.resolver_version = $resolver_version,
            r.resolved_at = datetime($resolved_at),
            r.reason = $reason
        """
        async with self._driver.session(database=self._database) as session:
            await session.run(
                query,
                canonical_id=record.canonical_id,
                merged_ids=list(record.merged_ids),
                resolver_id=record.resolver_id,
                resolver_version=record.resolver_version,
                resolved_at=record.resolved_at.isoformat(),
                reason=record.reason,
            )

    async def merges_for_entity(
        self,
        entity_id: str,
        *,
        allowed_acls: list[str] | None = None,
    ) -> list[MergeRecord]:
        # Bidirectional lookup — the id can appear as canonical or
        # merged.
        #
        # PR #47 review: two-step Cypher so the group is found first,
        # THEN all its edges are collected. Pre-review the one-step
        # pattern truncated merged_ids when queried from a merged
        # endpoint — graph A ← {B,C} queried on "B" returned
        # merged_ids=[B] (losing C), a real Article-12 audit gap.
        #
        # ACL pre-filter (PR #47 suggestion 2): optional allowed_acls
        # drops records where any endpoint entity has an acl_ref the
        # caller cannot see. CLAUDE.md "pre-filter when possible" —
        # safer default than relying on callers to post-filter.
        query = """
        // Step 1: find matching groups by their identifying tuple.
        MATCH (m:Entity)-[r:MERGED_WITH]->(c:Entity)
        WHERE c.id = $entity_id OR m.id = $entity_id
        WITH DISTINCT c,
             r.resolver_id AS resolver_id,
             r.resolver_version AS resolver_version,
             r.resolved_at AS resolved_at,
             r.reason AS reason
        // Step 2: collect every edge in each identified group.
        MATCH (m2:Entity)-[r2:MERGED_WITH {resolver_id: resolver_id}]->(c)
        WHERE r2.resolved_at = resolved_at
        WITH c, resolver_id, resolver_version, resolved_at, reason,
             collect(m2) AS merged_nodes
        // ACL pre-filter — canonical AND every endpoint must be visible.
        WHERE $allowed_acls IS NULL
           OR (
               (c.acl_ref IS NULL OR c.acl_ref IN $allowed_acls)
               AND ALL(mn IN merged_nodes
                       WHERE mn.acl_ref IS NULL OR mn.acl_ref IN $allowed_acls)
           )
        RETURN c.id AS canonical_id,
               [mn IN merged_nodes | mn.id] AS merged_ids,
               resolver_id, resolver_version, resolved_at, reason
        """
        async with self._driver.session(database=self._database) as session:
            result = await session.run(
                query,
                entity_id=entity_id,
                allowed_acls=allowed_acls,
            )
            records = await result.data()

        hits: list[MergeRecord] = []
        for row in records:
            resolved_at_raw = row["resolved_at"]
            # Neo4j returns its own DateTime; convert to stdlib datetime.
            if isinstance(resolved_at_raw, Neo4jDateTime):
                resolved_at = resolved_at_raw.to_native()
            else:
                resolved_at = resolved_at_raw
            hits.append(
                MergeRecord(
                    canonical_id=row["canonical_id"],
                    merged_ids=list(row["merged_ids"]),
                    resolver_id=row["resolver_id"],
                    resolver_version=row["resolver_version"],
                    resolved_at=resolved_at,
                    reason=row["reason"] or "",
                )
            )
        return hits

    async def close(self) -> None:
        await self._driver.close()
