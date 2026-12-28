-- Idempotent Ontos graph schema for PostgreSQL 18.
-- Tables live in a dedicated schema so this database can be shared with
-- `enclave` without colliding with retrieval tables. `__SCHEMA__` is
-- replaced with a validated identifier at initialize time.
--
-- Safe to run on every boot: CREATE ... IF NOT EXISTS, plus ADD COLUMN
-- IF NOT EXISTS for provenance fields added after the first release.

CREATE SCHEMA IF NOT EXISTS __SCHEMA__;

CREATE TABLE IF NOT EXISTS __SCHEMA__.entities (
    id TEXT PRIMARY KEY,
    type TEXT,
    canonical_name TEXT,
    aliases JSONB NOT NULL DEFAULT '[]'::jsonb,
    properties JSONB NOT NULL DEFAULT '{}'::jsonb,
    provenance_source_id TEXT,
    provenance_extractor_id TEXT,
    acl_ref TEXT,
    upsert_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.facts (
    id UUID PRIMARY KEY,
    subject_id TEXT NOT NULL REFERENCES __SCHEMA__.entities (id),
    object_id TEXT NOT NULL REFERENCES __SCHEMA__.entities (id),
    predicate TEXT NOT NULL,
    t_valid TIMESTAMPTZ NOT NULL,
    t_invalid TIMESTAMPTZ,
    ingested_at TIMESTAMPTZ NOT NULL,
    superseded_by UUID,
    acl_ref TEXT,
    prov_source_id TEXT NOT NULL,
    prov_extractor_id TEXT NOT NULL,
    prov_extractor_version TEXT NOT NULL,
    prov_ontology_id TEXT NOT NULL DEFAULT '',
    prov_ontology_version TEXT NOT NULL DEFAULT '',
    prov_confidence TEXT NOT NULL,
    prov_confidence_score DOUBLE PRECISION NOT NULL,
    prov_mapped_from_predicate TEXT,
    prov_doc_id TEXT,
    prov_chunk_id TEXT
);

ALTER TABLE __SCHEMA__.facts ADD COLUMN IF NOT EXISTS prov_doc_id TEXT;
ALTER TABLE __SCHEMA__.facts ADD COLUMN IF NOT EXISTS prov_chunk_id TEXT;

CREATE TABLE IF NOT EXISTS __SCHEMA__.merges (
    canonical_id TEXT NOT NULL,
    merged_id TEXT NOT NULL,
    resolver_id TEXT NOT NULL,
    resolver_version TEXT NOT NULL,
    resolved_at TIMESTAMPTZ NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    merged_ids JSONB NOT NULL,
    PRIMARY KEY (canonical_id, merged_id, resolver_id)
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.candidates (
    logical_id TEXT PRIMARY KEY,
    stored_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_key TEXT NOT NULL,
    acl_ref TEXT,
    payload JSONB NOT NULL
);

CREATE TABLE IF NOT EXISTS __SCHEMA__.sources (
    source_id TEXT NOT NULL,
    acl_ref TEXT,
    acl_key TEXT GENERATED ALWAYS AS (COALESCE(acl_ref, '')) STORED,
    PRIMARY KEY (source_id, acl_key)
);

CREATE INDEX IF NOT EXISTS ontos_entities_type_idx
    ON __SCHEMA__.entities (type);
CREATE INDEX IF NOT EXISTS ontos_entities_acl_idx
    ON __SCHEMA__.entities (acl_ref);
CREATE INDEX IF NOT EXISTS ontos_facts_subject_idx
    ON __SCHEMA__.facts (subject_id);
CREATE INDEX IF NOT EXISTS ontos_facts_object_idx
    ON __SCHEMA__.facts (object_id);
CREATE INDEX IF NOT EXISTS ontos_facts_predicate_idx
    ON __SCHEMA__.facts (predicate);
CREATE INDEX IF NOT EXISTS ontos_facts_acl_idx
    ON __SCHEMA__.facts (acl_ref);
CREATE INDEX IF NOT EXISTS ontos_facts_source_idx
    ON __SCHEMA__.facts (prov_source_id);
CREATE INDEX IF NOT EXISTS ontos_facts_passage_idx
    ON __SCHEMA__.facts (prov_doc_id, prov_chunk_id);
CREATE INDEX IF NOT EXISTS ontos_facts_validity_idx
    ON __SCHEMA__.facts (t_valid, t_invalid);
CREATE INDEX IF NOT EXISTS ontos_facts_open_idx
    ON __SCHEMA__.facts (id)
    WHERE t_invalid IS NULL;
CREATE INDEX IF NOT EXISTS ontos_candidates_acl_idx
    ON __SCHEMA__.candidates (acl_ref);
CREATE INDEX IF NOT EXISTS ontos_candidates_order_idx
    ON __SCHEMA__.candidates (source_key, logical_id);
CREATE INDEX IF NOT EXISTS ontos_merges_resolved_idx
    ON __SCHEMA__.merges (resolver_id, resolved_at);
