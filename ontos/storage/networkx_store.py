"""NetworkX store for dev / local iteration, with optional file persistence.

DEV ONLY. Not for regulated deploy — single-process, pickle-based
on-disk format, no crash safety beyond an atomic save, no concurrency
guarantees. Neo4j is the production backend.

Persistence format
------------------

When constructed with ``path=``, the store transparently loads from
and saves to that file. The on-disk payload is:

    b"ONTOS-NX-STORE-V2\\n" + pickle.dumps({"graph": ..., "facts": ...,
                                             "merges": ...})

Legacy format compat: files written under ``ONTOS-NX-STORE-V1``
(no ``merges`` key) load cleanly with an empty merges dict and get
rewritten under V2 on the next flush. One structlog info line
("networkx-store-migrated-from-legacy-format") fires per load.

``pickle`` is a Python-version-specific binary format, NOT a wire
format. The file is intended to live under the operator's own home
directory and be read + written only by the same user's `ontos` CLI.
Future format bumps (V3 and beyond) will accept V2 as legacy and
``StorageError`` on genuinely-unrecognised headers.

Save is atomic: ``write_bytes`` to ``<path>.tmp`` then ``replace``.
A crash mid-save leaves the previous valid file intact.
"""

from __future__ import annotations

import bisect
import contextlib
import heapq
import itertools
import pickle
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

import networkx as nx
import structlog

from ontos.extraction.base import RejectedCandidate
from ontos.resolver.base import MergeRecord
from ontos.runtime.models import Entity, Fact
from ontos.storage.base import (
    CrossAclUpsertError,
    FactAlreadyExistsError,
    FactNotOpenError,
    StorageError,
    StoredCandidate,
)
from ontos.storage.lexical import LexicalIndex, SearchMode
from ontos.storage.models import GraphScan, StoredEntity
from ontos.storage.sources import SourceRecord

log = structlog.get_logger(__name__)

# A visibility scope: exactly the arguments that decide which facts a
# search can see. One lexical index per scope, never shared between scopes.
type _Scope = tuple[frozenset[str] | None, str | None, datetime | None]
type _ReadOrder = tuple[float, str]
_LEXICAL_SCOPES_CACHED = 8


def _fact_alive_at(fact: Fact, ts: datetime | None) -> bool:
    if ts is None:
        return fact.t_invalid is None
    if fact.t_valid > ts:
        return False
    return fact.t_invalid is None or fact.t_invalid > ts


class NetworkxStore:
    """MultiDiGraph-backed store. Facts are edges; entities are nodes.

    Each edge key is the fact UUID so multiple facts between the same pair
    of entities can coexist.

    Pass ``path`` to persist state across process invocations (fixes #29).
    Omit ``path`` for an ephemeral in-memory store (what tests use).
    """

    # V2 adds the `_merges` payload key for persisted MergeRecords (#46).
    # V1 files load with an empty `_merges` default and get upgraded on
    # next flush — operators see a one-line structlog info and no action
    # is required.
    _MAGIC_HEADER = b"ONTOS-NX-STORE-V3\n"
    _LEGACY_MAGIC_HEADERS: tuple[bytes, ...] = (
        b"ONTOS-NX-STORE-V1\n",
        b"ONTOS-NX-STORE-V2\n",
    )

    def __init__(self, path: Path | None = None) -> None:
        self._graph: nx.MultiDiGraph[str] = nx.MultiDiGraph()
        self._facts: dict[UUID, Fact] = {}
        # Keyed on (canonical_id, merged_id, resolver_id) — idempotent on
        # re-record; last-write-wins on resolved_at. See #46 and the
        # GraphStore.record_merge Protocol docstring for semantics.
        self._merges: dict[tuple[str, str, str], MergeRecord] = {}
        # Keyed by candidate_storage_id; `_candidate_order` keeps
        # (source_id, id) sorted so pages are a bisect, not a full sort.
        self._candidates: dict[str, RejectedCandidate] = {}
        self._candidate_order: list[tuple[str, str]] = []
        self._source_acls: set[tuple[str, str | None]] = set()
        self._path: Path | None = path
        # Set by any state-mutating method; checked by `flush()` so that
        # read-only callers (e.g. `ontos query`) never rewrite the file —
        # that would clobber a concurrent writer's newer snapshot.
        self._dirty: bool = False
        # In memory only: never pickled by `flush` or returned by `scan`.
        self._lexical_scopes: OrderedDict[
            _Scope, tuple[LexicalIndex[_ReadOrder], dict[_ReadOrder, Fact]]
        ] = OrderedDict()
        if path is not None and path.exists() and path.stat().st_size > 0:
            self._load_from(path)

    @classmethod
    def from_scan(cls, scan: GraphScan) -> NetworkxStore:
        """Build an in-memory store from a backend-neutral graph snapshot.

        This restores stored node attributes directly rather than routing
        through ``upsert_entity``. ``StoredEntity`` intentionally allows
        minimal raw nodes whose type/canonical_name are unknown, while the
        ingestion-time ``Entity`` model requires both fields.
        """
        store = cls()

        for entity in scan.entities:
            store._graph.add_node(
                entity.id,
                type=entity.type,
                canonical_name=entity.canonical_name,
                aliases=list(entity.aliases),
                properties=dict(entity.properties),
                provenance_source_id=entity.provenance_source_id,
                provenance_extractor_id=entity.provenance_extractor_id,
                acl_ref=entity.acl_ref,
            )

        for fact in scan.facts:
            store._graph.add_node(fact.subject_id)
            store._graph.add_node(fact.object_id)
            store._graph.add_edge(
                fact.subject_id,
                fact.object_id,
                key=fact.id,
                fact=fact,
            )
            store._facts[fact.id] = fact

        for record in scan.merges:
            normalized_merged = [
                merged_id for merged_id in record.merged_ids if merged_id != record.canonical_id
            ]
            if not normalized_merged:
                continue

            normalized = record.model_copy(update={"merged_ids": normalized_merged})
            for merged_id in normalized_merged:
                key = (
                    record.canonical_id,
                    merged_id,
                    record.resolver_id,
                )
                store._merges[key] = normalized

        # Snapshot hydration is a load operation, not a mutation that
        # should trigger persistence.
        store._dirty = False
        return store

    def _load_from(self, path: Path) -> None:
        """Load state from path. Fail loud on magic mismatch or corrupt payload.

        Accepts the current magic header and any header in
        ``_LEGACY_MAGIC_HEADERS``; legacy loads log a one-line
        structlog info naming the migration so operators see what
        happened. Missing payload keys default to the empty collection
        for forward-compat with older on-disk formats.
        """
        raw = path.read_bytes()
        if raw.startswith(self._MAGIC_HEADER):
            payload_bytes = raw[len(self._MAGIC_HEADER) :]
        elif legacy := next(
            (h for h in self._LEGACY_MAGIC_HEADERS if raw.startswith(h)),
            None,
        ):
            log.info(
                "networkx-store-migrated-from-legacy-format",
                path=str(path),
                from_version=legacy.decode().strip(),
                to_version=self._MAGIC_HEADER.decode().strip(),
            )
            payload_bytes = raw[len(legacy) :]
        else:
            raise StorageError(
                f"{path} is not an Ontos NetworkxStore file "
                f"(missing {self._MAGIC_HEADER!r} or any legacy header "
                f"in {self._LEGACY_MAGIC_HEADERS!r}). Delete it or "
                "point at a different --storage-path."
            )

        try:
            payload = pickle.loads(payload_bytes)
        except (
            # Broadened to cover realistic version-drift cases where a
            # pickled module / class moved or was renamed between releases;
            # without ImportError / IndexError / TypeError here the raw
            # exception escapes and the "fail loud with StorageError"
            # contract is violated. Reported on PR #41.
            pickle.UnpicklingError,
            EOFError,
            AttributeError,
            ImportError,
            IndexError,
            TypeError,
            ValueError,
        ) as exc:
            raise StorageError(
                f"{path} has valid header but corrupt payload: {exc!r}. "
                "Delete it to start fresh, or restore from a backup. "
                "(Likely an Ontos version drift — pickled class moved or renamed.)"
            ) from exc
        try:
            self._graph = payload["graph"]
            # Pickled Pydantic objects retain their old __dict__. Rebuild
            # them so fields introduced after the pickle was written
            # receive their defaults (including mapped_from_predicate).
            self._facts = {
                fact_id: Fact.model_validate(fact.model_dump())
                for fact_id, fact in payload["facts"].items()
            }
            # Graph traversal reads edge attributes, not self._facts.
            # Both representations must reference the rebuilt Fact.
            for _, _, _, edge_data in self._graph.edges(keys=True, data=True):
                edge_fact: Fact = edge_data["fact"]
                edge_data["fact"] = self._facts[edge_fact.id]
            # V1 payloads lack "merges"; default to empty (the lazy
            # migration path — on next flush the file gets rewritten
            # under the current magic header with the new key).
            self._merges = payload.get("merges", {})
            stored_sources = payload.get("sources", [])
            # Accept the intermediate single-ACL registry payload too.
            if isinstance(stored_sources, dict):
                self._source_acls = set(stored_sources.items())
            else:
                self._source_acls = set(stored_sources)
            for candidate in payload.get("candidates", []):
                self._index_candidate(candidate)
        except (KeyError, TypeError) as exc:
            raise StorageError(
                f"{path} payload shape is not recognised: {exc!r}. "
                "File may be from a different Ontos version."
            ) from exc

    def flush(self, *, force: bool = False) -> None:
        """Persist state to self._path right now.

        No-op if path is None, or if nothing has mutated since the last
        load/flush (``self._dirty is False``). The dirty-gate stops
        read-only callers (`ontos query`) from rewriting the file —
        without it, a stale-snapshot query would clobber a concurrent
        ingest's newer facts on exit. Pass ``force=True`` to override
        (useful for tests and explicit "snapshot now" semantics).
        """
        if self._path is None:
            return
        if not self._dirty and not force:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_bytes(
            self._MAGIC_HEADER
            + pickle.dumps(
                {
                    "graph": self._graph,
                    "facts": self._facts,
                    "merges": self._merges,
                    "candidates": list(self._candidates.values()),
                    "sources": list(self._source_acls),
                }
            )
        )
        # Dev-store file: single-user, same-process-writer. Lock down
        # mode so a shared machine doesn't let other users plant a
        # malicious pickle at the predictable default path (pickle.loads
        # executes arbitrary code).
        # chmod not supported on this filesystem (rare, e.g. some mounts
        # on Windows); carry on.
        with contextlib.suppress(OSError):
            tmp.chmod(0o600)
        tmp.replace(self._path)  # atomic swap
        self._dirty = False

    async def get_source_record(
        self, source_id: str, *, acl_ref: str | None
    ) -> SourceRecord | None:
        """Privileged lookup by exact source and ACL scope."""
        if (source_id, acl_ref) not in self._source_acls:
            return None
        return SourceRecord(source_id, acl_ref)

    async def register_source(self, record: SourceRecord) -> None:
        """Register an exact source/ACL pair idempotently."""
        if not record.source_id.strip():
            raise ValueError("source_id must not be empty")
        if record.acl_ref is not None and not record.acl_ref.strip():
            raise ValueError("acl_ref must not be empty")

        identity = (record.source_id, record.acl_ref)
        if identity in self._source_acls:
            return

        self._source_acls.add(identity)
        self._dirty = True

    async def provenance_sources(self) -> set[SourceRecord]:
        """Every (source_id, acl_ref) pair on stored facts and candidates."""
        return {
            SourceRecord(fact.provenance.source_id, fact.acl_ref) for fact in self._facts.values()
        } | {
            SourceRecord(candidate.provenance.source_id, candidate.acl_ref)
            for candidate in self._candidates.values()
        }

    @property
    def path(self) -> Path | None:
        """The persistence path for this store, or None for in-memory."""
        return self._path

    async def add_fact(self, fact: Fact) -> None:
        if fact.id in self._facts:
            raise FactAlreadyExistsError(f"fact {fact.id} is already stored")
        self._insert_fact(fact)

    async def close_fact(
        self, fact_id: UUID, t_invalid: datetime, superseded_by: UUID | None = None
    ) -> None:
        current = self._facts.get(fact_id)
        if current is None:
            return
        if current.t_invalid is not None:
            raise FactNotOpenError(f"fact {fact_id} is already closed")
        self._close(current, t_invalid, superseded_by)

    async def supersede(self, new_fact: Fact, closes: Sequence[UUID]) -> None:
        # Validate everything first; the writes below cannot fail midway.
        if new_fact.id in self._facts:
            raise FactAlreadyExistsError(f"fact {new_fact.id} is already stored")
        to_close = []
        for fact_id in dict.fromkeys(closes):
            current = self._facts.get(fact_id)
            if current is None or current.t_invalid is not None:
                raise FactNotOpenError(f"fact {fact_id} is missing or already closed")
            to_close.append(current)
        self._insert_fact(new_fact)
        for current in to_close:
            self._close(current, new_fact.ingested_at, new_fact.id)

    def _insert_fact(self, fact: Fact) -> None:
        self._graph.add_node(fact.subject_id)
        self._graph.add_node(fact.object_id)
        self._graph.add_edge(fact.subject_id, fact.object_id, key=fact.id, fact=fact)
        self._facts[fact.id] = fact
        self._lexical_scopes.clear()
        self._dirty = True

    def _close(self, current: Fact, t_invalid: datetime, superseded_by: UUID | None) -> None:
        fact_id = current.id
        replacement = current.model_copy(
            update={"t_invalid": t_invalid, "superseded_by": superseded_by}
        )
        self._facts[fact_id] = replacement
        # The stubs type edge keys as str, but MultiDiGraph accepts any hashable
        # (see networkx MultiDiGraph.add_edge docs); we key on the UUID at runtime.
        self._graph[current.subject_id][current.object_id][fact_id]["fact"] = replacement  # type: ignore[index]
        self._lexical_scopes.clear()
        self._dirty = True

    async def upsert_entity(self, entity: Entity, *, acl_ref: str | None = None) -> None:
        # networkx.add_node(id, **attrs) merges attrs on repeated calls
        # (idempotent MERGE semantics). The persistence pickle serializes
        # the raw MultiDiGraph which carries node attrs natively, so a
        # second-process read sees these values without any format bump.
        existing_attrs = self._graph.nodes.get(entity.id, {})
        existing_type = existing_attrs.get("type")
        existing_acl = existing_attrs.get("acl_ref")

        # #48: fail-loud on cross-ACL overwrite. Pre-#48 silently kept
        # the stored ACL but overwrote attrs — letting one scope's
        # attrs become readable under another scope's ACL. Attrs are
        # NOT touched when this fires; no partial write. The audit
        # structlog line gives compliance operators an auditable
        # record of attempted boundary crossings without parsing
        # exception stack traces.
        if existing_acl is not None and existing_acl != acl_ref:
            # PR #49 review: do NOT log attempted_canonical_name. The
            # canonical_name may be restricted attribute content from
            # the attempting doc's ACL scope; log sinks are typically
            # readable by operators without those ACLs. Keep ids +
            # ACL refs only.
            log.warning(
                "cross-acl-upsert-rejected",
                entity_id=entity.id,
                stored_acl=existing_acl,
                attempted_acl=acl_ref,
            )
            raise CrossAclUpsertError(
                entity_id=entity.id,
                stored_acl=existing_acl,
                attempted_acl=acl_ref,
            )

        if existing_type is not None and existing_type != entity.type:
            # Last-write-wins is the stored contract for type, but
            # surface the drift so operators can audit a resolver bug
            # or an upstream schema change rather than seeing silent
            # overwrite.
            log.warning(
                "entity-type-overwrite",
                entity_id=entity.id,
                previous_type=existing_type,
                new_type=entity.type,
                canonical_name=entity.canonical_name,
            )

        # Safe write: same-ACL re-write or None → X upgrade. ACL
        # stays stable, attrs follow last-write-wins.
        effective_acl = existing_acl if existing_acl is not None else acl_ref
        self._graph.add_node(
            entity.id,
            type=entity.type,
            canonical_name=entity.canonical_name,
            aliases=list(entity.aliases),
            properties=dict(entity.properties),
            provenance_source_id=entity.provenance.source_id,
            provenance_extractor_id=entity.provenance.extractor_id,
            acl_ref=effective_acl,
        )
        self._lexical_scopes.clear()
        self._dirty = True

    async def get_fact(self, fact_id: UUID) -> Fact | None:
        return self._facts.get(fact_id)

    async def get_visible_fact(
        self,
        fact_id: UUID,
        *,
        acl_subject: str | None = None,
        allowed_acls: list[str] | None = None,
    ) -> Fact | None:
        fact = self._facts.get(fact_id)
        allowed_set = set(allowed_acls) if allowed_acls is not None else None
        if fact is None or not self._fact_visible(fact, acl_subject, allowed_set):
            return None
        return fact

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
        allowed_set = set(allowed_acls) if allowed_acls is not None else None
        if mode == "lexical":
            index, by_order = self._lexical_index(as_of, acl_subject, allowed_set)
            top = heapq.nsmallest(k, index.rank(query), key=lambda pair: (-pair[0], pair[1]))
            return [by_order[order] for _, order in top]
        if mode != "substring":
            raise ValueError(f"unknown search mode: {mode!r}")

        visible = self._visible_documents(as_of, acl_subject, allowed_set)
        needle = query.lower()
        matches: list[tuple[float, Fact]] = []
        for fact, fields in visible:
            lowered = [field.lower() for field in fields]
            hay = " ".join(lowered)
            if needle in hay:
                score = 1.0 if needle in lowered else 0.5 + (len(needle) / max(len(hay), 1)) * 0.5
                matches.append((score, fact))
        # Same order as Neo4jStore.search (#102).
        matches.sort(key=lambda pair: (-pair[0], *_read_order(pair[1])))
        return [fact for _, fact in matches[:k]]

    def _visible_documents(
        self,
        as_of: datetime | None,
        acl_subject: str | None,
        allowed_acls: set[str] | None,
    ) -> list[tuple[Fact, list[str]]]:
        """Text per visible fact: ids, predicate, and visible endpoint names (#82)."""
        visible: list[tuple[Fact, list[str]]] = []
        for fact in self._facts.values():
            if not _fact_alive_at(fact, as_of):
                continue
            if not self._fact_visible(fact, acl_subject, allowed_acls):
                continue
            fields = [fact.subject_id, fact.predicate, fact.object_id]
            for endpoint in (fact.subject_id, fact.object_id):
                fields += self._visible_names(endpoint, acl_subject, allowed_acls)
            visible.append((fact, fields))
        return visible

    def _lexical_index(
        self,
        as_of: datetime | None,
        acl_subject: str | None,
        allowed_acls: set[str] | None,
    ) -> tuple[LexicalIndex[_ReadOrder], dict[_ReadOrder, Fact]]:
        """The BM25 index over exactly this scope's visible facts (#134).

        Keyed by each fact's read order, which is unique and is the tie-break,
        so ranking a query needs no per-fact lookups. Every write that can
        change which facts or names a scope sees clears all scopes, so a
        cached index always equals a freshly built one.
        """
        scope: _Scope = (
            frozenset(allowed_acls) if allowed_acls is not None else None,
            acl_subject,
            as_of,
        )
        cached = self._lexical_scopes.get(scope)
        if cached is not None:
            self._lexical_scopes.move_to_end(scope)
            return cached
        visible = self._visible_documents(as_of, acl_subject, allowed_acls)
        built = (
            LexicalIndex((_read_order(fact), fields) for fact, fields in visible),
            {_read_order(fact): fact for fact, _ in visible},
        )
        self._lexical_scopes[scope] = built
        if len(self._lexical_scopes) > _LEXICAL_SCOPES_CACHED:
            self._lexical_scopes.popitem(last=False)
        return built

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
        allowed_set = set(allowed_acls) if allowed_acls is not None else None
        ranked: list[tuple[int, str]] = []
        for entity_id, attrs in self._graph.nodes(data=True):
            if not _entity_attrs_visible(attrs, acl_subject, allowed_set):
                continue
            if not self._has_visible_fact(entity_id, as_of, acl_subject, allowed_set):
                continue
            names = self._visible_names(entity_id, acl_subject, allowed_set)
            lowered = [entity_id.lower(), *(name.lower() for name in names)]
            if any(needle in value for value in lowered):
                ranked.append((0 if needle in lowered else 1, entity_id))
        ranked.sort()
        return [self._stored_entity(entity_id) for _, entity_id in ranked[:k]]

    def _has_visible_fact(
        self,
        entity_id: str,
        as_of: datetime | None,
        acl_subject: str | None,
        allowed_acls: set[str] | None,
    ) -> bool:
        edges = itertools.chain(
            self._graph.out_edges(entity_id, data=True),
            self._graph.in_edges(entity_id, data=True),
        )
        return any(
            _fact_alive_at(data["fact"], as_of)
            and self._fact_visible(data["fact"], acl_subject, allowed_acls)
            for _, _, data in edges
        )

    def _fact_visible(
        self,
        fact: Fact,
        acl_subject: str | None,
        allowed_acls: set[str] | None,
    ) -> bool:
        """A fact is visible only with its own ACL AND both endpoint entities.

        Entities carry their own ACL: a public fact can point at an entity
        a restricted document later claimed (#48 None -> X upgrade). `scan()`
        already hides such facts; every read path must agree, or the fact
        leaks the restricted entity's id.
        """
        return (
            _acl_allows(fact, acl_subject, allowed_acls)
            and _entity_attrs_visible(
                self._graph.nodes.get(fact.subject_id, {}), acl_subject, allowed_acls
            )
            and _entity_attrs_visible(
                self._graph.nodes.get(fact.object_id, {}), acl_subject, allowed_acls
            )
        )

    def _visible_names(
        self,
        entity_id: str,
        acl_subject: str | None,
        allowed_acls: set[str] | None,
    ) -> list[str]:
        """Canonical name and aliases, only if the caller may see the entity.

        Names are entity attributes and carry the entity's ACL, not the
        fact's: a public fact can point at an entity a restricted document
        later claimed (#48 upgrade). Matching that name would leak it.
        """
        attrs = self._graph.nodes.get(entity_id)
        if attrs is None or not _entity_attrs_visible(attrs, acl_subject, allowed_acls):
            return []
        names = [attrs["canonical_name"]] if attrs.get("canonical_name") else []
        return names + [alias for alias in attrs.get("aliases") or [] if alias]

    def _stored_entity(self, entity_id: str) -> StoredEntity:
        attrs = self._graph.nodes.get(entity_id, {})
        return StoredEntity(
            id=entity_id,
            type=attrs.get("type"),
            canonical_name=attrs.get("canonical_name"),
            aliases=list(attrs.get("aliases") or []),
            properties=dict(attrs.get("properties") or {}),
            provenance_source_id=attrs.get("provenance_source_id"),
            provenance_extractor_id=attrs.get("provenance_extractor_id"),
            acl_ref=attrs.get("acl_ref"),
        )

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
        if start not in self._graph:
            return []
        # Keyed by id: with direction="both" an edge is reached from each end.
        collected: dict[UUID, Fact] = {}
        frontier: set[str] = {start}
        seen: set[str] = {start}
        allowed_set = set(allowed_acls) if allowed_acls is not None else None

        for _ in range(depth):
            next_frontier: set[str] = set()

            for node in frontier:
                if direction in ("out", "both"):
                    for _, target, _, data in self._graph.out_edges(node, keys=True, data=True):
                        fact: Fact = data["fact"]
                        if not _fact_alive_at(fact, as_of):
                            continue
                        if relation and fact.predicate != relation:
                            continue
                        if not self._fact_visible(fact, acl_subject, allowed_set):
                            continue

                        collected.setdefault(fact.id, fact)

                        if target not in seen:
                            seen.add(target)
                            next_frontier.add(target)

                if direction in ("in", "both"):
                    for source, _, _, data in self._graph.in_edges(node, keys=True, data=True):
                        fact = data["fact"]
                        if not _fact_alive_at(fact, as_of):
                            continue
                        if relation and fact.predicate != relation:
                            continue
                        if not self._fact_visible(fact, acl_subject, allowed_set):
                            continue

                        collected.setdefault(fact.id, fact)

                        if source not in seen:
                            seen.add(source)
                            next_frontier.add(source)

            frontier = next_frontier
            if not frontier:
                break

        # Same order as Neo4jStore.traverse (#102).
        return sorted(collected.values(), key=_read_order)

    async def facts_for_entity(
        self,
        entity_id: str,
        *,
        as_of: datetime | None = None,
        acl_subject: str | None = None,
        allowed_acls: list[str] | None = None,
    ) -> list[Fact]:
        if entity_id not in self._graph:
            return []
        out: list[Fact] = []
        allowed_set = set(allowed_acls) if allowed_acls is not None else None
        for _, _, _, data in self._graph.out_edges(entity_id, keys=True, data=True):
            fact: Fact = data["fact"]
            if _fact_alive_at(fact, as_of) and self._fact_visible(fact, acl_subject, allowed_set):
                out.append(fact)
        for _, _, _, data in self._graph.in_edges(entity_id, keys=True, data=True):
            fact = data["fact"]
            if _fact_alive_at(fact, as_of) and self._fact_visible(fact, acl_subject, allowed_set):
                out.append(fact)
        return out

    async def entity_acl(self, entity_id: str) -> str | None:
        # PR #49: read-only ACL lookup used by IngestPipeline to
        # pre-check all extracted entities before any write — closes
        # the "partial writes before whole-doc skip" review finding.
        attrs = self._graph.nodes.get(entity_id, {})
        acl = attrs.get("acl_ref")
        return acl if isinstance(acl, str) else None

    async def source_has_other_acl(
        self,
        source_id: str,
        *,
        acl_ref: str | None,
    ) -> bool:
        return any(
            fact.provenance.source_id == source_id and fact.acl_ref != acl_ref
            for fact in self._facts.values()
        )

    async def entities_for_source(
        self,
        source_id: str,
        *,
        acl_ref: str | None = None,
    ) -> list[StoredEntity]:
        """Return raw entity endpoints ever cited by facts from source_id."""
        entity_ids: set[str] = set()

        for fact in self._facts.values():
            if fact.provenance.source_id != source_id:
                continue
            if fact.acl_ref != acl_ref:
                continue
            entity_ids.add(fact.subject_id)
            entity_ids.add(fact.object_id)

        entities: list[StoredEntity] = []
        for entity_id in sorted(entity_ids):
            attrs = self._graph.nodes.get(entity_id, {})
            entities.append(
                StoredEntity(
                    id=entity_id,
                    type=attrs.get("type"),
                    canonical_name=attrs.get("canonical_name"),
                    aliases=list(attrs.get("aliases") or []),
                    properties=dict(attrs.get("properties") or {}),
                    provenance_source_id=attrs.get("provenance_source_id"),
                    provenance_extractor_id=attrs.get("provenance_extractor_id"),
                    acl_ref=attrs.get("acl_ref"),
                )
            )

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

        allowed_set = set(allowed_acls) if allowed_acls is not None else None

        def _entity_visible(entity_id: str) -> bool:
            if include_all_acls:
                return True
            attrs = self._graph.nodes.get(entity_id, {})
            acl = attrs.get("acl_ref")
            if acl is None:
                return True
            if allowed_set is not None:
                return acl in allowed_set
            if acl_subject is not None:
                return bool(acl == acl_subject)
            return False

        visible_entity_ids = {
            entity_id for entity_id in self._graph.nodes if _entity_visible(entity_id)
        }

        facts: list[Fact] = []
        for fact in self._facts.values():
            if not include_closed and not _fact_alive_at(fact, as_of):
                continue
            if not include_all_acls and not _acl_allows(
                fact,
                acl_subject,
                allowed_set,
            ):
                continue
            # A visible fact must never reveal a forbidden raw endpoint id.
            if (
                fact.subject_id not in visible_entity_ids
                or fact.object_id not in visible_entity_ids
            ):
                continue
            facts.append(fact)

        # #100: `add_fact` creates untyped nodes for its endpoints. One is
        # exported only alongside a fact that names it; otherwise an id that
        # appears only in forbidden facts would reveal those facts exist.
        exported_entity_ids = (
            visible_entity_ids
            if include_all_acls
            else {
                entity_id
                for entity_id in visible_entity_ids
                if self._graph.nodes[entity_id].get("type") is not None
            }
            | {fact.subject_id for fact in facts}
            | {fact.object_id for fact in facts}
        )

        # Merge records are user-visible export data, so unlike the legacy
        # merges_for_entity(None) path they are always ACL-filtered here.
        merge_allowed_set = (
            allowed_set
            if allowed_set is not None
            else ({acl_subject} if acl_subject is not None else set())
        )
        merges: list[MergeRecord] = []
        seen_merges: set[tuple[str, str, str]] = set()

        for record in self._merges.values():
            dedupe_key = (
                record.canonical_id,
                record.resolver_id,
                record.resolved_at.isoformat(),
            )
            if dedupe_key in seen_merges:
                continue
            seen_merges.add(dedupe_key)

            # A historical snapshot must not show resolver decisions made later.
            if as_of is not None and record.resolved_at > as_of:
                continue

            if not include_all_acls and not self._merge_record_visible(record, merge_allowed_set):
                continue

            merges.append(record)
            # Older stores may contain merge audit endpoints that were never
            # explicitly upserted. Preserve those raw IDs as minimal nodes so
            # exporters never emit dangling MERGED_WITH relationships.
            exported_entity_ids.add(record.canonical_id)
            exported_entity_ids.update(record.merged_ids)

        entities: list[StoredEntity] = []
        for entity_id in exported_entity_ids:
            attrs = self._graph.nodes.get(entity_id, {})
            entities.append(
                StoredEntity(
                    id=entity_id,
                    type=attrs.get("type"),
                    canonical_name=attrs.get("canonical_name"),
                    aliases=list(attrs.get("aliases") or []),
                    properties=dict(attrs.get("properties") or {}),
                    provenance_source_id=attrs.get("provenance_source_id"),
                    provenance_extractor_id=attrs.get("provenance_extractor_id"),
                    acl_ref=attrs.get("acl_ref"),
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

    async def record_merge(self, record: MergeRecord) -> None:
        # Fan out one logical MergeRecord across (canonical, merged_id,
        # resolver_id) keys so merges_for_entity can find the record
        # from any endpoint.
        #
        # Normalize at write time: strip the canonical from merged_ids
        # before storing. ExactMatchResolver's convention includes the
        # winner's own id in merged_ids; the audit edge only shows real
        # consolidations, and reads must match Neo4j (which also strips
        # the self-loop). The normalized record is what merges_for_entity
        # returns — Protocol docstring documents the contract.
        normalized_merged = [m for m in record.merged_ids if m != record.canonical_id]
        if not normalized_merged:
            # No real consolidation (resolver only emitted the canonical
            # self-reference); nothing to record.
            return
        normalized = record.model_copy(update={"merged_ids": normalized_merged})
        for merged_id in normalized_merged:
            key = (record.canonical_id, merged_id, record.resolver_id)
            # Idempotent: re-recording the same (canonical, merged,
            # resolver) tuple is last-write-wins on resolved_at + reason.
            self._merges[key] = normalized
        self._dirty = True

    async def merges_for_entity(
        self,
        entity_id: str,
        *,
        allowed_acls: list[str] | None = None,
    ) -> list[MergeRecord]:
        # Dedupe on (canonical_id, resolver_id, resolved_at): one logical
        # MergeRecord fans out across multiple keys (one per merged_id)
        # but should be returned once from the audit view.
        #
        # PR #47 review: optional allowed_acls pre-filter drops records
        # whose canonical or any merged endpoint has an acl_ref the
        # caller cannot see. Readers that forget to filter would leak
        # the existence of a restricted entity's merge group — CLAUDE.md
        # forbids that.
        allowed_set = set(allowed_acls) if allowed_acls is not None else None
        seen: set[tuple[str, str, str]] = set()
        hits: list[MergeRecord] = []
        for (canonical, merged, _resolver), record in self._merges.items():
            if canonical != entity_id and merged != entity_id:
                continue
            dedupe_key = (
                record.canonical_id,
                record.resolver_id,
                record.resolved_at.isoformat(),
            )
            if dedupe_key in seen:
                continue
            if allowed_set is not None and not self._merge_record_visible(record, allowed_set):
                seen.add(dedupe_key)  # dedupe even skipped records to avoid re-check
                continue
            seen.add(dedupe_key)
            hits.append(record)
        return hits

    def _merge_record_visible(self, record: MergeRecord, allowed_set: set[str]) -> bool:
        """Return True iff every endpoint entity is visible under allowed_set.

        An endpoint is visible when its node's ``acl_ref`` is None (public)
        or appears in ``allowed_set``. If the node doesn't exist in the
        graph (e.g. a merged id that was never upserted), we treat it as
        public — the pipeline guarantees upserts come before fact writes
        in #38, but older stores may have gaps.
        """

        def _endpoint_visible(eid: str) -> bool:
            attrs = self._graph.nodes.get(eid, {})
            acl = attrs.get("acl_ref")
            return acl is None or acl in allowed_set

        if not _endpoint_visible(record.canonical_id):
            return False
        return all(_endpoint_visible(mid) for mid in record.merged_ids)

    def _index_candidate(self, candidate: RejectedCandidate) -> bool:
        from ontos.storage.base import candidate_storage_id

        candidate_id = candidate_storage_id(candidate)
        if candidate_id in self._candidates:
            return False
        self._candidates[candidate_id] = candidate
        bisect.insort(self._candidate_order, (candidate.provenance.source_id, candidate_id))
        return True

    async def add_candidates(
        self,
        candidates: list[RejectedCandidate],
    ) -> int:
        """Store untrusted candidates outside the trusted graph.

        Returns how many were new; duplicates of stored candidates are
        skipped (first write wins).
        """
        # Round-trip through a dict so validation actually runs: pydantic v2
        # returns an existing instance unchanged from `model_validate`.
        validated = [
            RejectedCandidate.model_validate(candidate.model_dump()) for candidate in candidates
        ]
        added = sum(self._index_candidate(candidate) for candidate in validated)
        if added:
            self._dirty = True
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
        """ACL-filtered, deterministically ordered candidate page."""
        from ontos.storage.base import decode_candidate_cursor

        if isinstance(limit, bool) or limit < 1:
            raise ValueError("limit must be positive")

        position = decode_candidate_cursor(after) if after is not None else None
        allowed = set(allowed_acls)
        start = bisect.bisect_right(self._candidate_order, position) if position else 0

        page: list[StoredCandidate] = []
        for _, candidate_id in itertools.islice(self._candidate_order, start, None):
            candidate = self._candidates[candidate_id]
            acl = candidate.acl_ref
            if (acl is None and include_public) or (acl is not None and acl in allowed):
                page.append(StoredCandidate(candidate=candidate, stored_id=candidate_id))
                if len(page) == limit:
                    break
        return page

    async def close(self) -> None:
        self.flush()
        # Keep the clear so existing in-memory callers see close() as a
        # reset. Persisted callers already have their state on disk; the
        # next NetworkxStore(path=same) rebuilds from the file.
        self._graph.clear()
        self._facts.clear()
        self._merges.clear()
        self._candidates.clear()
        self._candidate_order.clear()
        self._source_acls.clear()
        self._lexical_scopes.clear()


def _read_order(fact: Fact) -> tuple[float, str]:
    """Tie-break shared with Neo4jStore: oldest ingest first, then fact id.

    `timestamp()` because `Fact` doesn't require timezone-aware datetimes, and
    naive and aware values can't be compared directly.
    """
    return fact.ingested_at.timestamp(), str(fact.id)


def _entity_attrs_visible(
    attrs: dict[str, object],
    acl_subject: str | None,
    allowed_acls: set[str] | None,
) -> bool:
    """Same deny-by-default rule as `_acl_allows`, applied to an entity node."""
    acl = attrs.get("acl_ref")
    if acl is None:
        return True
    if allowed_acls is not None:
        return acl in allowed_acls
    if acl_subject is not None:
        return acl == acl_subject
    return False


def _acl_allows(
    fact: Fact,
    acl_subject: str | None,
    allowed_acls: set[str] | None,
) -> bool:
    """Deny-by-default when a fact declares an acl_ref and no caller identity is supplied.

    - `fact.acl_ref is None`: public. Always visible.
    - `allowed_acls is not None`: M2 authz-resolved path. Fact visible iff its
      `acl_ref` is in the resolved allow-list.
    - `allowed_acls is None` and `acl_subject is not None`: M1 shim (dev-only).
      Fact visible iff `fact.acl_ref == acl_subject`.
    - Both `None` and `acl_ref` set: DENY.
    """
    if fact.acl_ref is None:
        return True
    if allowed_acls is not None:
        return fact.acl_ref in allowed_acls
    if acl_subject is not None:
        return fact.acl_ref == acl_subject
    return False
