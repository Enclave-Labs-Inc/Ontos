"""#134: a repeat lexical query at 50k facts is at least 10x faster. Non-gate.

The first query in a scope does all the work every query did before #134:
filter the visible facts, tokenize them, build the statistics. Later
queries in the same scope reuse that index.
"""

from __future__ import annotations

import statistics
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from ontos.runtime.models import Confidence, Entity, Fact, Provenance
from ontos.storage.networkx_store import NetworkxStore

pytestmark = [pytest.mark.benchmark, pytest.mark.asyncio]

T0 = datetime(2026, 1, 1, tzinfo=UTC)
FACTS = 50_000
PREDICATES = ["works_at", "acquired", "partnered_with", "located_in", "reports_to"]
QUERIES = ["who works at acme 17", "globex acquired", "person 4242 reports", "berlin located"]


async def _store() -> NetworkxStore:
    provenance = Provenance(
        source_id="doc.md",
        extractor_id="bench",
        extractor_version="1",
        confidence=Confidence.EXTRACTED,
        confidence_score=1.0,
    )
    store = NetworkxStore()
    for n in range(FACTS):
        await store.add_fact(
            Fact(
                id=UUID(int=n + 1),
                subject_id=f"Person:person {n}",
                predicate=PREDICATES[n % len(PREDICATES)],
                object_id=f"Company:company {n % 997}",
                provenance=provenance,
                t_valid=T0,
                ingested_at=T0 + timedelta(seconds=n),
                acl_ref="acl:hr" if n % 10 == 0 else None,
            )
        )
    for n in range(997):
        await store.upsert_entity(
            Entity(
                id=f"Company:company {n}",
                type="Company",
                canonical_name=f"Acme Globex {n}",
                aliases=[f"Berlin Office {n}"],
                provenance=provenance,
            )
        )
    return store


async def test_repeat_query_is_at_least_10x_faster_at_50k_facts() -> None:
    store = await _store()

    started = time.perf_counter()
    first = await store.search(QUERIES[0], mode="lexical", allowed_acls=[])
    cold = time.perf_counter() - started

    repeats = []
    for query in QUERIES * 5:
        started = time.perf_counter()
        await store.search(query, mode="lexical", allowed_acls=[])
        repeats.append(time.perf_counter() - started)
    warm = statistics.median(repeats)

    print(f"\n{FACTS} facts: first query {cold * 1000:.1f} ms, repeat {warm * 1000:.2f} ms")
    assert first
    assert cold / warm >= 10
