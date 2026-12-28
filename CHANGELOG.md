# Changelog

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versioning follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Every release ships:

- a matching git tag `vX.Y.Z`,
- a PyPI wheel + sdist at `enclave-ontos==X.Y.Z` (imported as `import ontos`; the PyPI dist name is `enclave-ontos` because the `ontos` name was taken on PyPI),
- a GHCR container image at `ghcr.io/enclave-labs-inc/ontos:X.Y.Z`,
- a Helm chart `appVersion` bumped to match under `deploy/helm/ontos/Chart.yaml`.

See [RELEASING.md](RELEASING.md) for how a release is cut.

## [Unreleased]

### Added — PostgreSQL GraphStore for shared enclave databases (ENC-75)
- **`PostgresGraphStore`.** Ontos can persist the knowledge graph in
  PostgreSQL 18, including the same database `enclave` already uses.
  Select it with `ONTOS_STORAGE_BACKEND=postgres` or
  `ONTOS_GRAPH_BACKEND=postgres`, and point `ONTOS_GRAPH_DB_URL` at the
  database. Tables live in `ONTOS_GRAPH_SCHEMA` (default `ontos`).
- **Passage provenance.** `Provenance` gains optional `doc_id` and
  `chunk_id`. `source_id` is unchanged. Ingest stamps the pointers from
  `SourceDocument.doc_id` / `chunk_id` or matching metadata keys.
- **Strict integration mode.** `ONTOS_INTEGRATION_MODE=strict` refuses
  startup without JWT caller auth and an active authz backend, and
  rejects writes with `acl_ref=None`. The default remains `off`.
- **ACL-filtered BM25 and Personalized PageRank** run on the Postgres
  backend with the same visibility rules as NetworkX and Neo4j.

### Changed — lexical search caches its index per visibility scope (#134)
- **NetworkX.** The BM25 index and corpus statistics are built once per
  `(allowed_acls, acl_subject, as_of)` scope and reused. A repeat query at
  50k facts drops from about 0.5 s to about 15 ms.
- **Unchanged.** Results and ranks are identical to building the index per
  query. Scopes never share an index; any `add_fact`, `close_fact`,
  `supersede` or `upsert_entity` drops every cached scope. The cache is in
  memory only and never written to the store file or a scan.
- **Neo4j** still fetches and scores the visible corpus per query.

### Changed — BM25 is the default search (#119 phase 3)
- **New `auto` mode.** Search now defaults to `auto`, set per deployment
  with `ONTOS_SEARCH_MODE` (`auto` | `substring` | `lexical`). `auto`
  resolves to BM25 lexical ranking until an embedding backend exists.
- **Where it applies:**
  - the MCP `search` tool (its `mode` argument now defaults to `auto`);
  - keyword seeds in `ask` and `ontos query`.
- **Audit.** `search` records `mode` and `resolved_mode`; `ask` and
  `ontos query` record `search_mode`.
- **Upgrade note.** Natural-language `search` queries that returned
  nothing now return ranked facts, and partial-word queries such as "acm"
  no longer match. Set `ONTOS_SEARCH_MODE=substring` to keep the old
  behaviour.
- **Unchanged.** Direct `store.search()` and `DeterministicExecutor()` use
  stay `substring`.

### Added

- **`ontos sources backfill`** (#125): registers sources ingested before
  the source registry (#120), so `ontos reingest` accepts them.
  - Pairs come from the provenance of stored facts and candidates; a
    source id seen under several ACLs is reported, never registered.
  - Dry run by default (`--apply` writes); safe to rerun.
  - Requires `ONTOLOGY_APPROVER`; only sources the operator may `VIEW`
    are considered. Every run is Article-12 audited with counts and a
    keyed scope only. Works on NetworkX and Neo4j.
- **BM25 lexical search** (#119 phase 1): `search(..., mode="lexical")` is
  available on both backends and on the MCP `search` tool.
  - It ranks facts by their ids, predicate, and endpoint names and aliases,
    so a question like "who works at Acme?" now finds `works_at` facts.
  - Corpus statistics come only from facts the caller may see, so forbidden
    facts can't change visible results or ranks.
  - NetworkX and Neo4j return identical orderings.
  - The default stays `substring`. The mode used is recorded in the audit
    trail.
  - See `docs/lexical-search.md`.

## [0.10.0] - 2026-11-17 - scoped re-ingestion and stable entity identity

Completes the ontology-evolution loop from #66. After `ontos ontology
approve`, an operator lists the affected sources and re-ingests them one at a
time under their recorded ACL, with permissions rechecked before every write
and every decision in the Article-12 audit trail. Entity ids are now stable
and ACL-scoped, which fixes duplicate entities breaking `ask` (#121).
**Read the upgrade notes.**

### Upgrade notes
- **Entity ids changed.**
  - New ingests store `Type:casefolded name` ids. In a restricted document
    they carry an `@<digest>` ACL suffix, for example
    `Company:acme corp@3f2a…`.
  - Existing stores keep their old ids and need no migration: read-time
    consolidation treats same-type, same-name entities as one.
  - Anything that matched on the model's raw ids, such as scripts or saved
    exports, must switch to the new ids.
- **One person, one node per name.** Two different people with the same
  name in one document are now one entity.
- **New ingest warning.** A source ingested under a different ACL than
  before now gets a report warning, and its old facts are not superseded.
- **Source registry.**
  - Ingest now records each `(source_id, acl_ref)` pair, in the NetworkX
    pickle and as `:IngestedSource` nodes with a uniqueness constraint in
    Neo4j.
  - The NetworkX file format is unchanged; older stores load with an empty
    registry.
  - Sources ingested before this release must be ingested normally once
    before `ontos reingest` accepts them (#125).
- **`ontos reingest` needs deployment configuration:**
  - `ONTOS_AUDIT_DB_URL` and an explicit `ONTOS_AUDIT_SIGNING_KEY`;
  - `ONTOS_REINGEST_SOURCE_ROOT` and `ONTOS_REINGEST_OPERATOR_SUBJECT`;
  - a loopback Ollama;
  - the operator must hold `ontology_approver`, plus `VIEW` on the source's
    ACL.

  See `docs/scoped-reingest.md`.

### Added

- `ontos reingest` re-extracts one registered source under its exact
  recorded ACL (#66 M3-3, #120).
  - Authorization comes first: `ontology_approver` and `VIEW` are checked
    before the store is opened or any file is read.
  - The command loads only the selected `.txt`, `.md` or `.pdf`, with
    `O_NOFOLLOW` and no directory scan.
  - Before every graph mutation it rechecks permissions and the source
    registration.
  - Every decision is audited with keyed scope references, never raw
    source ids or ACLs.

- `ONTOS_REINGEST_RECHECK_SECONDS` (default `0`, maximum `300`) lets scoped
  re-ingest reuse a successful per-write authorization recheck for a bounded
  window instead of calling the authorization backend and source registry
  before every graph mutation (#126). Denials are never reused, and the
  window is recorded in the run's audit records.
- `ontos ontology affected-sources` lists the sources whose rejected
  evidence supports a signed migration record, split into those registered
  for `ontos reingest` and those not yet registered (#124). It requires
  `ontology_approver`, only considers evidence the operator may VIEW, and
  audits counts plus the same keyed scope reference `ontos reingest` records.
- `docs/scoped-reingest.md` now states that the source registry, not the
  file, is the ACL trust anchor, and how to register sources ingested
  before the registry existed (#127).

### Changed — readable SVG graph export
- **New layout for `ontos export svg`.**
  - Entities sit in one column per type, ordered so relationships flow left to
    right, and are colour-coded with a legend and a summary header.
  - Facts are curved, arrowed edges labelled with their predicate and source
    document. Parallel facts fan out, and same-type relationships arc around
    the column instead of cutting through the boxes between them.
  - Hover tooltips show provenance.
- **Unchanged.** Output stays deterministic and dependency-free, and keeps
  the same `data-*` metadata.

- `examples/demo/`: a one-command local demo (`run_demo.sh`: ingest, ask,
  an MCP agent, audit verification, SVG graph) and a deterministic
  walkthrough of `as_of`, ACL pruning and the audit chain (`walkthrough.py`).
  The demo re-asks when a small local model returns an empty query plan.

### Fixed — one real-world entity is one graph entity (#121, #122)
- **Duplicate entities broke `ask`.** The extractor stored whatever entity ids
  the model invented, and models are inconsistent: one #121 run gave a single
  "Acme Corp" two ids in one document and a third id in another. The
  resolver only compared entities within one document, and its merge records
  were never applied, so the graph held several "Acme Corp" nodes and
  "Who works at Acme Corp?" refused to guess.
- **Stable ids.** Entity ids are now derived from `(type, casefolded name)`,
  for example `Company:acme corp`. The same entity converges within and
  across documents, and rejected candidates use the same ids.
- **Scoped by ACL.** A restricted document's ids carry a digest of its ACL,
  so a same-named entity under another ACL stays a separate node (#48). The
  pipeline no longer refuses such documents.
- **Read-time consolidation.**
  - When a seed matches several entities the caller can see, an exact name
    or alias match wins.
  - Candidates with the same type and name are treated as one entity, which
    fixes stores written before this change without re-ingesting.
  - Different types, or merely similar names, still refuse to guess.
- **Empty entities are rejected (#122).** A triple whose subject or object
  has an empty id, name or type is dropped with a generic warning, never
  stored.
- **Behaviour changes.**
  - Two different people with the same name in one document are now one
    entity (the exact-match rule).
  - Stored ids no longer match the model's raw ids.
  - An exact seed name match is no longer treated as ambiguous.
  - Ingesting a source under a different ACL than before now adds a
    warning to the ingest report ("source also has facts under a
    different ACL; they are not superseded by this ingest"). The other
    ACL is never named. Before this change such a document either failed
    with a cross-ACL entity conflict, when raw ids happened to collide, or
    silently created a second copy.

## [0.9.0] - 2026-11-09 - ontology evolution: versioned ontologies, audited approval and verified migrations

Ontos can now evolve its ontology under review (#66 M3). An operator holding
the new `ontology_approver` role approves one evidence-backed suggestion with
`ontos ontology approve`. The change is recomputed from candidates the
approver may view, recorded in the Article-12 audit trail, and written out as
a new, never-overwritten ontology version and a **signed** migration record.
Nothing is activated automatically.

Once the operator activates a version, verified migrations project historical
facts onto it on every read surface. LLM-assisted suggestions are now
reproducible and pinned to a model digest, behind one explicit trust
boundary. **Read the upgrade notes.**

### Upgrade notes
- **Migrations are opt-in.** They are off unless `ONTOS_MIGRATIONS_DIR` and
  `ONTOS_ONTOLOGY_HISTORY_DIR` are both set; setting only one is an error.
  With them on:
  - every read path hides facts that have no ontology stamp, a different
    ontology id, or no verified path to the active version;
  - the privileged `--include-acl-mask` export is exempt;
  - see `docs/ontology/m3-1-migrations.md` before enabling on an existing
    graph.
- **Migration records must be signed.** Verified reads refuse a migration
  without a valid `approval_signature`, so create migrations with
  `ontos ontology approve` rather than by hand. Signatures use a key derived
  from the audit signing key, which means **rotating
  `ONTOS_AUDIT_SIGNING_KEY` requires re-signing existing migrations**.
- **New `ontology_approver` relation.** `ontology_reviewer` and
  `audit_exporter` don't imply it. Grant it explicitly in OpenFGA.
- **M2b suggestions need the model installed.** `--llm-model` resolves the
  model digest from the local Ollama before reading evidence and fails if the
  model isn't pulled.
- **Suggestion output and audit shape changed.**
  - `generator_version` is now `model@sha256:<digest>`.
  - Outcome records add `prompt_schema_sha256` and `skipped_count`, and a
    `cancelled` decision.
  - Refused backends appear with `generator_trust: "refused"`.
  - CLI JSON gains a `generation` block.
  - Combined output is sorted.
  - Excess model proposals count once in `invalid_count`.
- **Stricter `OntologySuggestion`.**
  - Labels must be identifiers of at most 64 characters.
  - LLM-assisted kinds require a lower_snake_case `observed_predicate` and
    `extractor_versions`.
  - `add_pattern` rejects `observed_predicate`.
- **Python API changes.**
  - `require_approved_suggestion_backend` returns an
    `ApprovedSuggestionBackend` token, not the backend.
  - The endpoint policy moved to `ontos.llm.local_endpoint`; the old
    `ontos.ontology.suggestion_endpoint` path still works.
- **Additive.** `Provenance.mapped_from_predicate` appears in MCP responses
  and every export format. NetworkX stores and `.pkl` snapshots saved by
  0.8.0 load correctly.

### Added — audited ontology approval and signed migrations (#66 M3-2, #117)
- **`ontos ontology approve --acting-on-behalf-of SUBJECT`**, run by a
  trusted local operator. It takes `--base-version`, `--new-version`, a
  `--change-file` holding exactly one change (`add_pattern`,
  `map_to_existing` or `new_relation_type`), `--acl-ref` and two output
  paths.
- **Authorization.** It requires `ontology_approver` plus VIEW on the
  supporting evidence. The change is recomputed only from candidates the
  approver may view, and an approver without VIEW gets the same "No such
  suggestion" as for a nonexistent one.
- **Audit-first and fail-closed.** The request is audited before any
  candidate is read, and permissions are rechecked before granting and again
  before publishing. `approval_granted` is persisted before either file is
  written, and evidence references are HMAC-keyed.
- **Safe outputs.** Neither file may already exist, the base version must
  match the active ontology, and rollback removes only files this run
  created.
- **Signed migration records.** Each record carries an HMAC over its
  canonical form, keyed with a purpose-specific subkey of the audit signing
  key. The MCP server, `ontos query`, exports and the executor refuse
  migrations that are unsigned or tampered with. Verification needs no audit
  lookup, so retention pruning of the approval event doesn't invalidate a
  migration.
- **Suggestions skip already-mapped predicates.** Suggestions and approvals
  share the final validation pass.

### Changed — one trust boundary and one validation path for M2b (#90)
- **Explicit approval registry.** `APPROVED_SUGGESTION_BACKENDS` lists the
  exact classes allowed to receive candidate evidence; subclasses and
  spoofed objects are still refused. Backends prove a local transport
  through a public `attest_local_transport()`. The gate no longer reads
  Ollama internals, so a sovereign Scribe adapter can be added without
  editing the gate.
- **Checked once per request.** `require_approved_suggestion_backend`
  returns a sealed `ApprovedSuggestionBackend` that only the gate can mint.
  The pipeline and request layers accept that token instead of repeating
  the sovereignty check (previously up to four times per request).
- **No import cycle.** The loopback endpoint policy moved to
  `ontos.llm.local_endpoint`, with a re-export at the old path.
- **One label rule, one final validation.**
  - Every relation-label check uses `ontos.ontology.labels`; the regex was
    defined five times before.
  - The ontology-consistency filter now runs once, over M2a and M2b output
    together.
  - `map_to_existing` can now target an existing uppercase relation such as
    `WORKS_AT`. Membership in the ontology is what makes a target safe, so it
    is no longer rejected for not being lower_snake_case.

### Fixed — M2b suggestion correctness and CLI output (#90)
- **Stable order.** M2a and M2b suggestions are sorted together by
  `(acl_ref, kind, pattern, observed_predicate)`, instead of following the
  model's response order.
- **Stricter `OntologySuggestion`.**
  - Every label must be an identifier of at most 64 characters, which rejects
    values such as `DROP TABLE x;`.
  - `map_to_existing` and `new_relation_type` require a lower_snake_case
    `observed_predicate` and `extractor_versions`.
  - `add_pattern` rejects `observed_predicate`.
  - A new relation must keep the observed predicate.
- **Skipped evidence is reported.** Candidates whose predicate isn't
  lower_snake_case (e.g. `employedBy`) are counted as `skipped_count` in the
  audit and the CLI, instead of being dropped silently. Ontology loading is
  unchanged.
- **CLI `generation` block.** Shows mode, generator id and pinned version,
  `invalid_count`, `skipped_count` and the outcome audit `query_id`.
- **Specific failure hints.** The CLI distinguishes connection refused, a
  model that isn't installed (or a 404), timeouts, an oversized prompt and a
  refused backend. Response bodies are never printed.

### Fixed — M2b suggestion audit and reproducibility (#90)
- **Cancellation is audited.** A cancelled model call (Ctrl-C, task cancel)
  now writes a `cancelled` outcome record before re-raising. The trail no
  longer ends at `request_started`.
- **Pinned model version.** `generator_version` is now `model@sha256:<digest>`,
  resolved once per run from the local Ollama `/api/tags` before any evidence
  is read. Outcome records also carry `prompt_schema_sha256`, covering the
  system prompt, response schema and sampling options. A model that isn't
  installed fails before candidates are read.
- **Reproducible generation.** Suggestion requests send `temperature=0`,
  `seed=0` and an explicit `num_ctx`. A prompt that wouldn't fit is refused
  before sending, and a prompt Ollama reports as filling the window fails the
  request instead of returning truncated results.
- **Refused backends are named.** A refused backend appears in the outcome
  record as `generator_id` with `generator_trust: "refused"`, so a trust
  refusal is distinguishable from a model failure.
- **`invalid_count` is consistent.** A response padded with excess proposals
  counts as one invalid response, like any other.

### Added — versioned ontologies and verified migrations (#66 M3-1, #111)
- **Predicate mappings.** Ontology YAML gains `predicate_mappings`, each
  scoped to one subject type, observed predicate and object type. The
  extractor normalises a mapped predicate before validation and records the
  original in `Provenance.mapped_from_predicate`.
- **Declarative migration records** for additive changes (`add_pattern`,
  `map_to_existing`, `new_relation_type`), with non-overwriting generation of
  versioned ontology and migration files.
- **Verified migrations.** `ONTOS_MIGRATIONS_DIR` and
  `ONTOS_ONTOLOGY_HISTORY_DIR` load a migration chain. The chain must be
  complete and acyclic and end at the active version, and every step is
  verified against the historical ontology files. Misconfiguration stops the
  server at boot.
- **Old stores still load.** NetworkX stores and `.pkl` snapshots saved
  before `mapped_from_predicate` existed load correctly.

### Fixed — verified migrations apply to every read surface (#112)
- **The gap.** M3-1 hid facts without a verified migration path from `ask`
  and `ontos query` only. The MCP `search`, `traverse`, `explain` and
  `provenance` tools and `ontos export` still returned them.
- **Every read surface now projects through the same verified registry.**
  - Excluded facts can't bridge traversals or `--entity` export
    neighbourhoods.
  - Exports drop untyped endpoints that only excluded facts name.
  - `provenance` answers `null` for an excluded fact.
  - `search` refetches to fill `k`.
- **Nothing reported back.** Audit records name the ontology results were
  projected onto, and never what was excluded.
- **Exempt:** the privileged `--include-acl-mask` export, which audits
  stored state.

## [0.8.0] - 2026-11-03 - persistent audit, bitemporal integrity and read-path hardening

`ontos serve` now keeps its Article-12 audit trail in Postgres, and
`ontos query` and `ontos ingest` write audit records too. Every tool
failure is audited, and nothing runs when the audit store is unavailable.
Store writes can no longer rewrite fact history, and supersession is
atomic. Read paths hide facts and exported entities that would reveal
restricted entities. Neo4j reads are deterministic and no longer
enumerate every path. `ask` can run under `ontos serve` with a local
Ollama planner, and ontology suggestions can be LLM-assisted from a local
model (#66 M2b). **Read the upgrade notes: this release has breaking
changes.**

### Upgrade notes
- **Breaking: `ONTOS_ENV=prod` requires `ONTOS_AUDIT_DB_URL`.** Without
  it, `ontos serve` refuses to boot. The Helm chart already sets it from
  the `ontos-audit-db` Secret.
- **Breaking: audit is fail-closed.**
  - An MCP tool call whose audit record can't be written fails with
    `audit unavailable`. A transport rejection (401/403) becomes a 500.
  - `ontos query` and `ontos ingest` exit with code 1 before running if
    the audit store can't be opened.
- **Async database URLs only.** Audit DB URLs must use an async driver:
  `postgresql+asyncpg://` (install the new `postgres` extra; the image
  includes it) or `sqlite+aiosqlite://`. `.env.example` previously listed
  sync URLs that were always rejected.
- **Bounded arguments.** MCP `search` `k` must be 1–100 and `traverse`
  `depth` 1–10. Values outside those ranges are rejected and audited.
- **Breaking for custom `GraphStore` implementations.**
  - `add_fact` must reject an existing id (`FactAlreadyExistsError`).
  - `close_fact` must refuse an already-closed fact (`FactNotOpenError`).
  - Stores must implement the new atomic `supersede(new_fact, closes)`,
    which ingest now calls.
- **Fewer results by design.** Facts whose endpoint entities the caller
  can't see are no longer returned (#91). Ordinary exports omit untyped
  entities that no exported fact names (#100); `--include-acl-mask`
  exports are unchanged.
- **`ask` errors.** `ask` is disabled until `ONTOS_PLANNER_BACKEND=ollama`
  and `ONTOS_ONTOLOGY_PATH` are set. Planning failures return a fixed
  message instead of the planner's error text.
- **Ranking changes.** Search ordering is now deterministic. Traversals
  return each fact once, and executor scores use true hop distances.
  Expect rankings to differ from 0.7.0.
- **New `ontos query --acting-on-behalf-of SUBJECT`.** Without it, `ontos
  query` still sees public facts only.

### Performance — Neo4j traverse no longer enumerates every path (#104)
- **The problem.** `traverse` matched `(start)-[:RELATES*1..depth]-(end)` and
  deduplicated relationships afterwards. Variable-length matching enumerates
  every path, which grows exponentially with depth on dense graphs.
- **The fix.** It now expands one hop per query, breadth-first like NetworkX,
  inside a single read transaction. Each relationship is visited once per
  level, and the ACL, validity and relation filters apply at every hop.
- **Same results.** A fact is reachable through a visible path within `depth`
  hops exactly when one of its endpoints is reached within `depth - 1`, so the
  result set is unchanged.
- **Benchmark.** On a 40-node clique at depth 4 the traversal takes 2.6s.
  Before this change the run didn't finish within the 4-minute limit.

### Fixed — executor reports each fact's real hop distance (#103)
- **Wrong distances.** `DeterministicExecutor` stamped every fact a traversal
  step returned with one hop. With `TraversalStep(depth=3)`, a fact three
  hops from the seed scored like a direct neighbour, and `hops_from_seed`
  was wrong.
- **The fix.** Each fact's distance from the step's start is now computed
  over the step's results, following the step's direction, and adds up across
  steps. Distances are computed before migration translation, so a fact the
  migration drops can't make the facts beyond it look unreachable.

### Fixed — storage reads are deterministic and match across backends (#102)
- **Neo4j `search`** applied `LIMIT k` to an unordered match, so the top-k set
  could change between calls. It now scores matches exactly like NetworkX
  (exact field match 1.0, otherwise by match length). Ties go to the oldest
  `ingested_at`, then `fact_id`. A raw node's placeholder name no longer
  affects the score.
- **NetworkX `traverse(direction="both")`** returned an edge once from each
  end. It now returns each fact once.
- **Ordering.** Both backends return traversals in the same ingest order.

### Fixed — `ask` works under `ontos serve` and hides planner errors (#101)
- **`ask` can now be enabled.** Nothing ever built a planner for the server,
  so `ask` always answered "no planner configured". Set
  `ONTOS_PLANNER_BACKEND=ollama` with `ONTOS_PLANNER_MODEL`,
  `ONTOS_PLANNER_URL`, `ONTOS_PLANNER_TIMEOUT` and `ONTOS_ONTOLOGY_PATH`.
  Only the local Ollama backend is offered, so planning stays inside the
  customer's VPC. An unknown backend, or a missing ontology, stops the server
  at boot.
- **Planner errors are no longer echoed.** A failed plan used to return
  `str(exc)` to the caller and write it into the audit record; that text comes
  from the model or provider. Callers now get "the question could not be
  planned". The audit record and logs carry only the error type.

### Security — exports no longer reveal entities named only by forbidden facts (#100)
- **The leak.** `add_fact` creates an untyped endpoint node for every id it
  references. `scan()`, which every `ontos export` format uses, treated those
  ACL-less nodes as public. An export therefore dropped a restricted fact but
  still listed its endpoint, which proves the hidden fact exists. This was the
  same leak #82 and #91 fixed for search, traversal and entity search.
- **The fix, in NetworkX and Neo4j.** An untyped node is now exported only
  when a fact or merge record in the same scan names it. Typed entities follow
  their own ACL as before. The privileged `--include-acl-mask` export is
  unchanged.

### Fixed — `ontos query` and `ontos ingest` are audited (#94)
- **One Article-12 record per invocation.** Both commands touched the graph
  without writing any record. They now write one each, success or failure, to
  `ONTOS_AUDIT_DB_URL` (the default is the local SQLite chain, as with
  `ontos export`). The record is written before results are printed.
  - `ontos query` records the plan, the returned fact ids and the
    authorization decisions.
  - `ontos ingest` records the ids of the facts it wrote, plus counts,
    extractor and ontology versions. Warnings and errors are left out because
    they can quote document text.
- **Fail closed.** If the audit store is unavailable, neither command plans,
  extracts or reads anything.
- **`ontos query --acting-on-behalf-of SUBJECT`.** Returns only the facts
  SUBJECT may view, resolved through the configured authz backend. The subject
  is asserted by the local operator, recorded as `operator_asserted`, and is
  not authenticated. Without the flag, queries still see public facts only.
- **The dev signing-key warning goes to stderr**, so the JSON on stdout stays
  parseable.

### Fixed — store writes never rewrite history (#95)
- **`close_fact` no longer rewrites a closed fact.** Closing an already-closed
  fact used to move its `t_invalid` and replace `superseded_by` in both
  backends. It now raises `FactNotOpenError`. Closing a missing fact is still
  a no-op.
- **A duplicate `add_fact` is rejected in both backends** with
  `FactAlreadyExistsError`. Before this, NetworkX replaced the fact in place
  and Neo4j created a second edge with the same `fact_id`.
- **Supersession is atomic.** The new `GraphStore.supersede(new_fact, closes)`
  adds the new fact and closes the old ones together; ingest now uses it.
  Neo4j runs it in one transaction. NetworkX validates everything before
  writing. A failed supersede leaves the store unchanged, where a failed
  close used to leave two active facts in one scope.
- **Shared tests.** The NetworkX compliance tests and the Neo4j integration
  tests run the same checks.

### Fixed — `ontos serve` persists its audit trail (#93)
- **Article-12 records no longer vanish on restart.** `ontos serve` (live and
  `--snapshot`) always used the in-memory audit sink and never read
  `ONTOS_AUDIT_DB_URL`, though the Helm chart sets it. With the variable set,
  the server now writes to the persistent hash-chained sink
  (`PostgresAuditEmitter`) and creates its table at startup. Without it,
  records stay in memory (dev only), and `ONTOS_ENV=prod` refuses to boot.
- **Tool calls, transport rejections (401/403) and the `audit` tool all use
  the persistent sink.** The request path now awaits the async sink.
- **Fail closed.** If an audit record cannot be written, the call fails with
  `audit unavailable` and returns no data. A transport rejection becomes a
  500. Sink error text is never returned or logged.
- **Records carry the real version.** `model_versions.runtime` is now the
  package version, replacing the hard-coded `0.0.1`.
- **New `postgres` extra (`asyncpg`), included in the container image.**
  Before this the image could not connect to a Postgres audit DB.
  `.env.example` now uses async drivers (`sqlite+aiosqlite://`,
  `postgresql+asyncpg://`); the sync URLs it listed were always rejected.

### Fixed — every MCP tool failure is audited
- **Some tool failures left no Article-12 record.** After authentication, a
  malformed `as_of`, a malformed `fact_id`/`query_id`, an authz backend outage
  or a store error escaped the tool with no audit record, against the
  audit-first rule. Every tool failure now writes one record with the decision
  `invalid_request`, `authorization_error` or `error`.
- **Callers get a safe message.** Errors return a generic `ToolError` and never
  echo backend text; only the error type is logged (`mcp-tool-failed`).
- **`search` `k` is bounded to 1–100 and `traverse` `depth` to 1–10.**
  Previously NetworkX had no depth cap, a huge `k` returned everything, and a
  negative `k` silently dropped results. Out-of-range values are rejected and
  audited.
- **Gate-blocking test.** It reads the tool list from the server, so any new
  tool must either be covered or be explicitly listed as having no validated
  arguments.

### Fixed — security: facts exposing restricted endpoint entities
- **Read paths checked only the fact's own ACL.** `search`, `traverse`,
  `explain` (`facts_for_entity`), `provenance` (`get_visible_fact`) and
  `search_entities` ignored the ACL of the fact's endpoint entities.
- **Effect:** a public fact pointing at an entity that a restricted document
  later claimed (the #48 None → X upgrade) was returned to callers without
  access, revealing the restricted entity's id. `scan()` and exports already
  hid such facts; this happened on both backends, and through the executor
  and `ask`.
- **Now:** a fact is visible only if the caller may see the fact **and** both
  endpoint entities. Neo4j traversal also requires every node on the path to
  be visible.
- **Compatibility:** callers without access to an endpoint entity no longer
  receive facts touching it. That is the intended behaviour.

### Added — sovereign ontology suggestions (#66 M2b, #89)
- `ontos ontology suggestions list --llm-model MODEL` enables
  LLM-assisted ontology suggestions using a local Ollama model.
  Omitting the flag preserves deterministic M2a behavior.
- M2a `add_pattern` suggestions run first. Only unresolved
  unknown relationship types reach Ollama. The result combines
  deterministic and validated LLM suggestions.
- M2b supports `map_to_existing` and `new_relation_type`.
  New relationship names must match the observed predicate.
- Model requests are separated by source ACL and split into
  batches of at most 100 distinct patterns per request.
- The model receives only entity-type labels, safe predicates,
  permitted mappings and request-local candidate indexes.
  Candidate identities, source IDs and ACL values are excluded.
- Suggestions are validated against the active ontology, with
  supporting evidence and HMAC references computed server-side.
- `--ollama-timeout SECONDS` sets the request timeout, defaulting
  to 180 seconds. The value must be positive and finite.
- M2b accepts only the approved local Ollama adapter through
  an HTTP loopback endpoint. Remote Ollama endpoints, injected
  HTTP clients, redirects, proxies and bridge LLMs are refused.
- All requests remain authorized and audited, with generation
  mode, approved generator identity/version and invalid proposal
  counts in audit metadata. Suggestions are not persisted or
  written into the trusted graph.

### Compatibility notes — ontology suggestion consumers
- The serialized `OntologySuggestion` shape now includes
  `mapped_relation_type`, `proposed_relation_type`,
  `observed_predicate` and `extractor_versions`. Existing M2a
  `add_pattern` results include null values for the first three
  fields and an empty list for `extractor_versions`.
- M2a suggestion audit arguments now include `invalid_count: 0`.
- M2b audit records identify LLM-assisted generation separately
  from deterministic M2a generation. Approved generator ID and
  version are recorded in M2b outcome audit metadata.
- Consumers using a strict JSON schema or exact audit-field
  matching must account for these additional fields.
- `--llm-model` does not replace deterministic suggestions;
  it adds eligible LLM-generated suggestions.
- M2b uses the existing trusted-local-operator identity boundary.
  No remotely callable ontology suggestion tool is introduced.
- Approval, ontology migration and document re-ingestion remain
  outside M2b and are planned for M3.


## [0.7.0] - 2026-10-29 - MCP authentication, rejected-candidate retention and ontology suggestions

MCP callers can now be authenticated with JWTs from the customer's own
IdP, and identity comes from the verified token instead of tool
arguments. Relationships the ontology rejects can be retained (opt-in)
in a separate candidate store, inspected, and turned into deterministic
`add_pattern` suggestions, with audited CLIs gated on
`ontology_reviewer` plus source-level VIEW. Entities now resolve by
canonical name and alias. Several security fixes land alongside:
permission checks on `provenance` / `audit_lookup`, keyed audit
references for candidates, a hardened export push guard, and an entity
name leak in Neo4j search. **Read the upgrade notes: this release has
breaking changes.**

### Upgrade notes
- **Breaking: an unauthenticated server no longer binds beyond
  loopback.** With `ONTOS_AUTH_MODE=none` (the default), `ontos serve`
  and `python -m ontos.runtime.server` refuse a non-loopback
  `ONTOS_LISTEN_HOST` such as `0.0.0.0`. To fix:
  - configure `ONTOS_AUTH_MODE=jwt`, or
  - set `ONTOS_ALLOW_UNAUTHENTICATED_BIND=1` (dev only).
  
  The bundled `docker-compose.yml` sets the opt-in. The Docker image does
  not, so a bare `docker run` needs one of the two.
- **Helm:** the chart now defaults to `auth.mode: jwt` and fails to
  render until `auth.issuer`, `auth.audience` and one key source
  (`auth.jwksUri` or `auth.publicKeySecretRef.name`) are set. To keep an
  unauthenticated deployment, set `auth.mode: none` and
  `auth.allowUnauthenticatedBind: true`.
- Every MCP Article-12 record now starts with an `authn` entry in
  `policy_decisions`. Consumers that read `policy_decisions[0]` as the
  authz decision should match on `policy` instead.
- **Custom `GraphStore` implementations must add `get_visible_fact(...)`**,
  the ACL-filtered fact lookup used by read surfaces. `get_fact` remains
  the unfiltered write-path lookup. Both bundled stores implement it.
- `provenance` and `audit_lookup` now enforce read permissions (#78).
  Callers relying on reading facts outside their ACLs, or other
  principals' audit records, now get `null`. Grant `audit_exporter` on
  `audit` (OpenFGA) to readers of other principals' records.
- **Custom `GraphStore` implementations must add
  `search_entities(query, *, as_of, k, acl_subject, allowed_acls)`** (#82).
  Both bundled stores implement it.

### Fixed — release packaging (Tier 0)
- **The container image now runs the Helm chart's defaults.** It installs
  the `neo4j` and `authz` (OpenFGA) extras from `uv.lock` in a two-stage
  build. Before, a default chart install (`ONTOS_STORAGE_BACKEND=neo4j`)
  failed at startup with `ModuleNotFoundError: No module named 'neo4j'`.
- **Neo4j schema setup now runs on the runtime path.** `ontos serve`, via
  the MCP server lifespan, and the `ingest`, `query`, `export`,
  `ontology candidates` and `ontology suggestions` commands call
  `Neo4jStore.initialize()`. Production databases previously ran without
  indexes, without the rejected-candidate uniqueness constraints, and
  without the candidate migration.
- **CI builds and smoke-tests the image on every change**: backend imports,
  non-root uid, and refusal of an unauthenticated public bind. The release
  workflow also checks that the Helm chart's `version`, `appVersion` and
  image tag match the release version.

### Fixed — entity lookup by name (#82)
- **`search` matches canonical names and aliases.** It now also matches the
  canonical names and aliases of a fact's endpoint entities, not only ids and
  the predicate. "Who works at Atlas Robotics?" found nothing when the
  company's id was `"2"`.
- **Both backends use the same matching rule.** Neo4j matched names but not
  ids; it now matches ids, the predicate, and names and aliases.
- **Security: Neo4j search leaked restricted entity names.** It matched the
  canonical name of an endpoint entity regardless of that entity's ACL, so a
  caller could probe the name of a restricted entity through a public fact.
  Names and aliases now match only for entities the caller may see.
- **New `GraphStore.search_entities` resolves entities by id, name or alias.**
  It matches only entities the caller can see that have at least one visible
  fact alive at `as_of`. Raw nodes carry no ACL of their own, so this keeps
  entities known only through forbidden facts hidden.
- **The `SeedByEntity` fallback resolves names through `search_entities`.** A
  popular entity can no longer crowd a namesake out of the 50-fact search
  window, which used to silently resolve to the wrong entity. The fallback
  still refuses to guess when several entities match.
- **The planner prompt no longer says stored ids are "typically" names.**

### Added — deterministic ontology suggestions (#66 M2a, #84)
- `ontos ontology suggestions list --ontology <yaml>` proposes `add_pattern`
  changes when a rejected candidate's relation and entity types already exist
  in the ontology but the directed pattern is missing.
- Suggestions are computed on demand from the caller's VIEW-filtered
  candidates and are never persisted or written to the trusted graph.
- Each suggestion comes from a single ACL; there is no cross-ACL aggregation.
- Support counts unique `(source, subject, object)` evidence. Supporting
  candidates are referenced only by keyed HMAC references.
- Candidates stamped with another ontology version are excluded.
- Access requires `ontology_reviewer` plus source VIEW, as for candidate
  inspection, and permissions are re-checked before generation. Every request,
  denial and failure is audited.
- CLI only, in a trusted local operator context. No model calls in M2a.

### Fixed — M2a follow-ups (#85)
- **Revocation is a denial.** Revoking the reviewer role or VIEW during a
  suggestions request is audited as `deny` and reported as "denied" (it was
  `authorization_error` / "failed").
- **Secondary audit failures are logged.** When the audit sink fails on the
  failure path too, the request still fails with its original error, and an
  `ontology-suggestions-failure-audit-failed` event records both error types.
- **`OntologySuggestion` validates kind against fields.** `add_pattern`
  requires a pattern; the M2b kinds are rejected until they are specified.

### Added — rejected-candidate retention and inspection (#66 M1, #68)
- **`ontos ingest --retain-rejected-candidates`** (off by default) keeps
  relationships that fail ontology validation as typed `RejectedCandidate`
  records. Each holds the raw triple, the rejection reason, partial
  provenance and the source document's ACL.
- **Candidates live in a separate `CandidateStore`**: NetworkX V3 pickles
  (V1/V2 still load) and Neo4j `:RejectedCandidate` nodes. They are never
  part of search, traversal, scans, exports, Bloom or snapshots.
- **`ontos ontology candidates list`** inspects them in a trusted local
  operator context. It requires the `ontology_reviewer` relation plus VIEW
  on each candidate's source ACL, and audits every attempt. There is no MCP
  tool for candidates yet.
- **Rejection warnings in ingest reports are sanitized**, so they no longer
  carry raw ids or predicates.

### Fixed — security
- **Candidate audit references are keyed (#72, #77).** Inspection logged
  unkeyed SHA-256 candidate ids and cursor hashes, which an audit reader
  could test guesses against. It now logs an HMAC under a subkey of the
  audit signing key (`AuditSink.derive_key`). The audit field
  `after_cursor_sha256` is renamed to `after_cursor_ref`.
- **The export push guard can no longer be bypassed (#74, #76).**
  `ontos export neo4j --push` could reach the operational database
  through a loopback or DNS alias of its host, a differently cased
  database name, or a NetworkX-sourced export. Hosts are now compared by
  every resolved identity, names case-insensitively, and the guard applies
  whenever an operational Neo4j is configured.

### Fixed — rejected-candidate retention follow-ups (#73, part 1)
- **Entity ids that change between runs no longer duplicate candidates.**
  Same-source entity reconciliation now remaps rejected candidates' raw ids,
  as it already did for entities and facts.
- **Candidates carry `ingested_at`**, set the first time they are retained
  and kept on later re-ingests. It is not part of candidate identity.
- **The pipeline stamps `provenance.source_id` from the document**, as it
  already did for `acl_ref`, so an extractor can't attribute candidates to
  another source.
- **`IngestReport.candidates_retained` counts only newly stored candidates.**
  `CandidateStore.add_candidates` now returns that count (an upgrade note for
  custom stores).
- **Candidate `source_id` must be non-empty.** An empty one couldn't
  round-trip through the pagination cursor.
- **NetworkX candidate storage is indexed.** Adding 10k candidates in
  batches of 20 dropped from about 15 s to 0.2 s, and paging all of them
  from about 12 s to 0.01 s. Storage-boundary validation now actually
  re-validates.
- **Neo4j gets a `(source_key, logical_id)` index for inspection paging.**
- **Both backends reject `limit=True`.**

### Fixed — permission checks on record lookups (#78)
- **`provenance(fact_id)`** returned any fact by id, whatever the caller's
  ACLs. It now resolves `allowed_acls` like `search` and filters in the
  store (`GraphStore.get_visible_fact`). It gained an optional
  `acting_on_behalf_of` argument for `ONTOS_AUTH_MODE=none`.
- **`audit_lookup(query_id)`** returned any principal's Article-12 record.
  It now returns only the caller's own records, or any record for holders
  of `audit_exporter` on `audit`.
- In both tools, a forbidden record gets the same `null` response and the
  same audit outcome as a nonexistent one. The caller can read its own
  audit records back, so a distinct outcome would reveal that the record
  exists.

### Fixed — candidate inspection CLI and audit (#73, part 2)
- **Setup failures in `ontos ontology candidates list` are now audited.**
  An unusable authz backend or candidate store writes an Article-12
  `authorization_error` / `storage_error` record and exits 1 with a short
  message, no traceback. If the audit store itself can't initialise, the
  command fails closed before reading anything.
- **Only real request errors (bad limit, bad cursor) report "Invalid
  candidate inspection request" (exit 2).** Storage and audit failures
  report "Candidate inspection failed" (exit 1), matching the audit trail.
- **`--limit` is range-checked by the audited inspection service**, so an
  out-of-range value leaves an `invalid_request` record, as the library
  already did.
- **A failing audit-sink close no longer turns a completed, audited listing
  into exit 1**, and can't mask an earlier error.
- **`serve --snapshot` reports the pickle's real format** (for example
  `ontos-nx-store-v3`) and warns that V3 dev stores can contain retained
  candidates.
- **The candidate compliance tests now assert the decision, subject and
  agent of each record**, not just that the fields are present.

### Added — MCP caller authentication (#69)
- `ONTOS_AUTH_MODE=jwt` verifies a bearer JWT on every MCP request
  against a customer-configured issuer and audience. The key source is
  either a pinned public key (`ONTOS_AUTH_PUBLIC_KEY_FILE`, no network
  access) or the IdP's JWKS over https (`ONTOS_AUTH_JWKS_URI`).
  Optional `ONTOS_AUTH_REQUIRED_SCOPES` and `ONTOS_AUTH_ALGORITHM`.
- The authorization principal is the token's `sub`; the agent is the
  RFC 8693 `act.sub` claim, or the client id. A caller can no longer
  read as another user by passing a different `acting_on_behalf_of`:
  a value that disagrees with the token is rejected.
- Rejections are audited, both at the transport (401/403, token never
  recorded) and per tool for calls that arrive without a verified token.
  Clients get a generic `authentication failed`.
- Gate-blocking compliance tests run a real HTTP server with JWT auth.
  They read the tool list from the server, so every newly registered
  tool is covered automatically.

## [0.6.0] - 2026-10-12 - graph export and Bloom visualization

Operators can now see the graph Ontos built: neutral export formats
(GraphML, Cypher, JSON-LD, SVG), a direct push to a separate Neo4j
visualization database with a ready-made Bloom perspective, and
snapshot serving from those text formats. Exports are ACL-filtered by
default and every export attempt writes an Article-12 record. The CLI
also gains an invocation-wide `--storage <url>` override.

### Upgrade notes
- **Custom `GraphStore` implementations must add two methods:**
  `scan(...)` (backend-neutral export snapshot, ACL-filtered at the
  store boundary) and `entities_for_source(...)` (write-path lookup used
  by ingest). The bundled NetworkX and Neo4j stores implement both.
- The default dev audit DB URL is now
  `sqlite+aiosqlite:///./audit-logs/audit.sqlite` (was
  `sqlite+pysqlite://…`, which the async emitter rejected).
  `aiosqlite` moved from the `dev` extra to a runtime dependency, and
  `sqlalchemy` is now `sqlalchemy[asyncio]` (see Fixed).
- Neo4j stores get a new `fact_source_idx` relationship index, created
  idempotently on startup.

### Added — graph export + Neo4j Bloom (#32, #56)
- `ontos export {neo4j,graphml,svg,json-ld}`. Entities map to nodes and
  facts to edges, keeping `t_valid` / `t_invalid` / `superseded_by` /
  `acl_ref` / confidence / source and extractor provenance plus the
  ontology id/version. Resolver history is exported as `MERGED_WITH`.
- `ontos export neo4j` writes idempotent `MERGE`-based Cypher
  (`cypher.txt` by default). `--push bolt://… --user … --password …
  --database …` writes straight to a **separate** visualization
  database, with an index per label and labels / relationship types
  derived from the ontology and sanitized. The push refuses to target
  the operational Ontos database.
- Views: `--as-of`, `--include-closed`, `--entity ID --hops N`.
- **ACL-aware:** deny-by-default; `--acting-on-behalf-of` resolves the
  caller's `view` grants before the scan. `--include-acl-mask` exports
  across ACL boundaries with stamps preserved and requires the new
  `audit_exporter` relation (`ontos.authz.AUDIT_EXPORTER`;
  `InMemoryAuthz(audit_roles=…)`).
- **Article-12 on every export:** ordinary exports, privileged
  exports (`audit_exporter=allow`) and denied privileged attempts
  (`deny`, zero facts recorded) each emit an audit record.
- `ontos serve --snapshot` now loads `.jsonld`, `.graphml` and Cypher
  (`.cypher` / `.txt`) snapshots in addition to `.pkl`. The text formats
  are the safe choice for untrusted snapshots, since pickle is not.
- `scripts/bloom-perspective.json`: Bloom perspective for the starter,
  fintech and pharma ontologies (27 node categories, 46 relationship
  types, `canonical_name` → `id` captions, `predicate` edge captions,
  saved views for public / ACL-scoped / active / closed facts).
  Setup and the operational vs visualization schema split are in
  `docs/visualization.md`.

### Added — `--storage <url>` CLI override (#37, #57)
- Top-level `ontos --storage <url>` sets graph storage for one
  invocation without touching env vars: `networkx://`,
  `networkx:///path.pkl`, `neo4j://host:port/db`, `neo4j+ssc://…`,
  `bolt+s://…`. `--storage-password-env VAR` reads the Neo4j password
  from an env var. Embedding it in the URL works but is discouraged.
- Applies to `serve`, `ingest`, `query` and `export` (#62).
  `--storage` with `--storage-path` is rejected; `serve --snapshot`
  rejects live-storage options.
- Neo4j connection settings now live on `RuntimeConfig`, and
  `build_store()` reads them from there instead of `os.environ`.
  Passwords are redacted from config reprs, CLI errors, logs and
  Article-12 payloads.

### Changed — ingest and extraction
- Re-ingesting the same source reuses its previous raw entity ids when
  `(type, canonical_name)` matches exactly one prior entity, so
  repeated ingests don't create duplicate nodes. An unsafe id
  collision skips the document under `skip_and_log` and raises under
  `fail_fast`.
- `LlmExtractor` strips type decoration (`Person:Alice`,
  `Alice (Person)`) from `canonical_name` and rejects a response that
  maps one raw id to two different identities.
- The extraction prompt now includes relation descriptions and stricter
  direction and naming rules. This can shift extraction output compared
  with 0.5.0.
- Supersession: an exact same-source re-assertion of a fact is a no-op
  for every cardinality (previously only singular relations).

### Fixed
- **Audit emitter on Apple Silicon (#58, #59):** `sqlalchemy` only
  installed `greenlet` for some `platform_machine` values, excluding
  macOS `arm64`, so every async audit write (and therefore every
  `ontos export`) failed there. Now depends on `sqlalchemy[asyncio]`.
  CI gains a `macos-14` (arm64) unit + compliance job.
- **`as_of` without a UTC offset (#60, #61)** (e.g. `2026-06-01`) is
  now interpreted as UTC across `ontos export --as-of` and the MCP
  `search` / `traverse` / `explain` tools. Previously it crashed the
  NetworkX store, matched nothing on Neo4j, and on the MCP tools failed
  before the audit record was written.
- **`--as-of` exports (#60, #61)** no longer include merge records
  resolved after the requested time.
- **`ontos --storage … export` (#62, #63)** used to silently ignore
  `--storage` and export the default dev store. The `--push` guard
  now checks the resolved config (env or `--storage`) and compares
  `host:port`, so `neo4j://` vs `bolt://` can't get past it.

## [0.5.0] - 2026-10-07 - sovereignty signals and offline operation

Three deliverables that tighten the sovereign posture (BRIDGE
guardrails on all cloud LLM backends), unlock offline review
(snapshot MCP server over a frozen graph), and fix a real
Article-12 correctness bug under concurrency (Postgres audit chain
forks). CHANGELOG keeps `[Unreleased]` empty for the next cycle.

### Added — Anthropic (Claude) LLM backend + sovereignty guardrails
- `AnthropicBackend` in `ontos/llm/anthropic.py`, behind a new
  `[anthropic]` extra. Implements both `LLMBackend` (extraction) and
  `LLMPlannerBackend` (planning) with Claude structured outputs
  (`messages.parse`), using the same Pydantic response models as
  `OpenAIBackend` — both adapters accept and reject identical output.
  Default model `claude-opus-5`.
- Server-side refusal fallbacks enabled by default (`fallbacks=False`
  opts out). A refusal from the whole chain raises a typed
  `AnthropicRefusalError`; `max_tokens` truncation raises with the
  limit in the message. Both surface through `LlmExtractor` /
  `LlmPlanner` as `ExtractionError` / `PlannerError`.
- `LLMUsage` (`ontos/llm/usage.py`): `AnthropicBackend.usage`
  accumulates input / output / cache tokens per instance, with
  `snapshot()` and subtraction for per-run deltas. Protocols unchanged.
- `ontos ingest` / `ontos query` gain `--llm-backend
  [ollama|anthropic]` (default `ollama` — no behavior change),
  `--anthropic-model`, and `--anthropic-api-key-env` (default
  `ANTHROPIC_API_KEY`). Missing key or unknown backend exits 2 with
  an actionable message. Anthropic runs print token usage to stderr.
- **BRIDGE sovereignty guardrails** (new, `ontos/llm/_sovereignty.py`):
  every BRIDGE backend construction emits a loud structlog
  `bridge-backend-instantiated` warning so operators of in-VPC
  deploys see the posture break in logs. In `ONTOS_ENV=prod` the
  backend refuses to instantiate — `SovereigntyError` — unless
  `ONTOS_ALLOW_BRIDGE_BACKENDS=1` is also set (opt-in disclosed in
  the error message). Mirrors `ontos.runtime.server`'s dev-signing-
  key default-refuse pattern.
- `OpenAIBackend` retroactively marked BRIDGE too — same instantiation
  warning and the same prod-env refusal. The `openai` pyproject
  extra description carries the posture. Pre-this-change the
  OpenAIBackend ran silently in prod environments; parity with
  Anthropic closes that gap.

### Changed — shared structured-output models
- `_ExtractionResponse`, `_PlanResponse`, and `_reify_plan` moved
  from `ontos/llm/openai.py` to `ontos/llm/_structured.py`.
  `ontos.llm.openai` re-exports the models, so existing imports keep
  working.

### Added — `ontos serve --snapshot` MCP server over a frozen graph (#33)
- New CLI flag that boots a read-only MCP server bound to a frozen
  `NetworkxStore` pickle snapshot. All existing read tools (`search`,
  `traverse`, `explain`, `provenance`, `audit_lookup`, `ask`) work
  unchanged against the snapshot; a new `snapshot_info` tool reports
  a content-hash id, the file's mtime, format, and ontology stamp
  so orchestrators can disambiguate across sources. Deliberately
  does NOT report `fact_count` (unfiltered total would leak forbidden-
  fact existence across ACLs) or the absolute path (leaks server
  filesystem layout).
- `snapshot_info` emits an Article-12 audit record on every call,
  threading through the same `_emit` closure the other MCP tools use —
  it's registered inside `build_server(snapshot_metadata=...)`, not
  at the CLI shim layer.
- The loaded store's `_path` is set to `None` after load; the
  "frozen" guarantee is structural (`flush()` early-returns) rather
  than left to the convention that today's six tools don't write.
- Honors bitemporal `as_of`, ACL filtering, and the Article-12 audit
  chain exactly as the live server does.
- Dispatches on file extension: `.pkl` / `.pickle` loads today's
  `ONTOS-NX-STORE-V2` format. JSON-LD / GraphML / Cypher paths will
  plug in once #32 lands (dispatch wired, loaders deferred).
- Mutually exclusive with `--storage-path` — the snapshot serves a
  frozen file, `--storage-path` binds the live dev store.
- WARNING: today's snapshot format is a Python pickle; the loader's
  magic-header check is a FORMAT check only (rejects non-Ontos files),
  NOT a safety mitigation — a crafted pickle with the right prefix
  still runs. Only load snapshots from trusted sources until #32's
  text formats land. A one-time structlog warning
  (`snapshot-pickle-loaded`) fires at load.

### Fixed — PostgresAuditEmitter chain forks under concurrency
- `emit_async` read the latest `prev_hash` and inserted the new row
  without any lock, so two concurrent emitters could chain off the
  same parent — after which `verify_chain_async()` reported the log
  as tampered. Writers now take a transaction-scoped Postgres
  advisory lock keyed on the audit table before reading `prev_hash`.
  SQLite is unaffected (it serializes writers already).

### Added — PostgresAuditEmitter `schema=`
- `PostgresAuditEmitter(engine, key, schema="...")` and
  `from_url(..., schema=...)` place the audit table in a named
  Postgres schema, so several independent hash chains (e.g. one per
  tenant) can share one database. Default (`None`) is unchanged.
- `count_async` uses a SQLAlchemy `count()` instead of raw SQL, so it
  respects the schema.

## [0.4.0] - 2026-10-06 - storage audit maturity

Four storage-layer invariants shipped together: Entity.type persists
across restart, resolver merges carry an audit edge, cross-ACL
entity writes fail loud instead of leaking attrs, and every fact
carries the ontology version it was extracted under. Unblocks #32
(exports) and #33 (snapshot MCP) — both can now interpret facts
across schema evolutions.

### Added — Ontology-version stamp on every fact + lazy migration (#34)
- `Provenance` gains `ontology_id` and `ontology_version` fields;
  both default to `""` for back-compat so pre-#34 Fact pickles,
  pre-#34 Neo4j edges, and 40+ existing test fixtures stay valid
  without edits. `LlmExtractor` populates both from the active
  `Ontology` on every extracted Fact and Entity.
- `Ontology` gains a top-level `id` field (default `"ontos.unknown"`;
  `docs/ontology/examples/starter.yaml` carries `ontos.starter`).
- New `ontos.migration` package: `OntologyMigration` Protocol
  (mirrors `SupersessionPolicy`'s shape), `MigrationRegistry` with
  BFS version-hop resolution + strict mode + multi-migrations-per-edge
  bundling, and three built-ins — `PredicateRename`,
  `PredicateDeprecate`, `CardinalityTighten`.
- `DeterministicExecutor` accepts an optional `current_ontology` +
  `migration_registry`; facts fetched during `_expand` are
  translated through the registry before PPR / path-flow scoring.
  Stored facts stay bitemporally immutable — only the read-side
  projection is translated. Migration events land in
  `ExecutionResult.warnings` for the Article-12 audit trail.
- `Neo4jStore` persists `prov_ontology_id` + `prov_ontology_version`
  as plain RELATES edge props (no index needed — these aren't query
  predicates). Pre-#34 edges with no ontology props still load:
  `_edge_props_to_fact` defaults both to `""`, which the registry
  treats as "unstamped" (pass-through with warning under non-strict,
  drop under strict).
- Unblocks #32 (exports can carry the schema identity in their
  manifest) and #33 (snapshot MCP manifest can stamp the schema a
  snapshot represents).

### Deferred (follow-up PR)
- `--strict-ontology` server/CLI flag plumbing. The registry
  supports strict mode programmatically today; wiring it through
  the CLI/server construction path is a separate concern.

### Fixed — cross-ACL attribute leak on upsert_entity (#48)
- `GraphStore.upsert_entity` now rejects writes that would change an
  entity's `acl_ref` to a different non-None value (or to None, which
  would unmask a restricted entity). Pre-#48 the ACL stayed on the
  first write but attrs got overwritten by any subsequent ingest
  regardless of scope — a Finance-scoped caller could read HR-sourced
  attrs under the Finance ACL. New `CrossAclUpsertError(StorageError)`
  is raised; `IngestPipeline.run()` routes it through the existing
  `ErrorPolicy` the same way it already routes `ExtractionError`
  (whole-doc skip under `SKIP_AND_LOG` preserves the "every fact
  subject/object has a backing typed node" invariant).
- Neo4j: the pre-write check runs inside a `session.execute_write`
  transaction so a rejected cross-ACL upsert rolls back atomically —
  no partial state lands.
- A `structlog.warning("cross-acl-upsert-rejected", entity_id=...,
  stored_acl=..., attempted_acl=..., attempted_canonical_name=...)`
  event fires at the raise site so compliance operators can audit
  attempted boundary crossings without parsing exception traces.
- Downstream: #46's `merges_for_entity(allowed_acls=...)` is now
  consistently safe — the "stored ACL but different-scope attrs"
  state that could silently leak through the merge-visibility
  pre-filter cannot occur. ACL and attrs can never drift apart.
- New semantics table: `None → None`, `None → X`, `X → X` proceed
  with last-write-wins on attrs; `X → None` and `X → Y` raise.
- Credit: @ALEKS0805 caught this while prepping #32's exporter.

### Added — MergeRecord persistence (#46)
- `GraphStore.record_merge(record)` + `merges_for_entity(entity_id)`
  Protocol methods. Idempotent on `(canonical_id, merged_id,
  resolver_id)`; last-write-wins on `resolved_at`. Mirrors #38's
  `upsert_entity` pattern.
- `IngestPipeline.run()` now calls `record_merge` for every merge
  the resolver cascade emits, between the resolver call and the
  fact-write loop. New `IngestReport.merges_recorded: int` counter.
- `NetworkxStore` pickle format bumped `ONTOS-NX-STORE-V1` →
  `ONTOS-NX-STORE-V2`. Load-time back-compat for V1 files
  (missing `_merges` defaults to empty); logs a structlog
  `networkx-store-migrated-from-legacy-format` info line once per
  load. Existing dev-store pickles upgrade transparently on the
  next ingest/flush.
- `Neo4jStore`: new `[:MERGED_WITH]` edge type (merged → canonical)
  with `resolver_id`, `resolver_version`, `resolved_at`, `reason`
  as edge properties. New `merge_record_idx` on
  `(resolver_id, resolved_at)` for audit queries.
- Self-loops skipped at write time — `ExactMatchResolver` includes
  the canonical in `merged_ids` by convention, but the audit edge
  only shows real consolidations.
- Pre-#46, every `MergeRecord` the resolver emitted was dropped on
  the floor after a single-run merge-count tally — a quiet
  Article-12 gap for entity-consolidation audits. Unblocks #32's
  `MERGED_WITH` edge export surface.

### Added — Entity.type persistence (#38)
- `GraphStore.upsert_entity` Protocol method — idempotent entity
  write with MERGE semantics. Accepts optional `acl_ref` so entities
  extracted from restricted documents inherit the doc's ACL on
  first write. Implemented in both `NetworkxStore` and `Neo4jStore`;
  both fire a `structlog.warning` ("entity-type-overwrite") when
  the type changes between writes so operators can audit the drift
  against the resolver's `MergeRecord`.
- `IngestPipeline.run()` now calls `upsert_entity` for every
  extracted entity before the fact-write loop, threading
  `doc.acl_ref` through. Pre-#38, extracted `Entity` objects were
  seen by the resolver (for merge counts) and then dropped on the
  floor — the resulting graph had untyped nodes with no provenance
  pointer. Unblocks #32 (Neo4j Bloom + exports) and sets the pattern
  #34 (ontology-version stamp) will follow.
- Neo4j: new `entity_type_idx` on `(:Entity).type` so #32's
  type-filtered exports stay O(matching-nodes) on 10k+ node
  graphs. Lazy migration — existing untyped nodes get `type` on
  the next ingest that touches them; no destructive one-shot.
- `Entity.properties` on Neo4j are stored as a **JSON-encoded
  string** (not a map) because Neo4j node properties can only be
  primitives or arrays of primitives. Readers decode via
  `json.loads(n.properties)`.
- `NetworkxStore` nodes now carry `type`, `canonical_name`,
  `aliases`, `properties`, `acl_ref`, `provenance_source_id`,
  `provenance_extractor_id` attrs. Pickle format unchanged
  (`nx.MultiDiGraph` serializes node attrs natively) — no
  `ONTOS-NX-STORE-V1` magic bump; existing dev-store pickles
  stay readable.
- **ACL semantics are first-write-wins.** An entity first stamped
  by a restricted doc stays restricted even when a later public
  ingest re-upserts it — prevents a silent downgrade that would
  expose the entity's name via #32's exporter. Operators who need
  to broaden an entity's ACL use a dedicated admin path, not
  routine ingest.
- **Read-side ACL contract** documented on the Protocol: backends
  that persist entity attrs MUST filter at read time on `acl_ref`
  the same way `search` / `traverse` / `facts_for_entity` already
  do for facts. Returning an entity's attrs to a caller who can't
  see any fact citing it would leak the entity's existence — the
  permission-aware-traversal invariant forbids that.

### Changed — Protocol surface
- `GraphStore` Protocol gains one method (`upsert_entity`).
  Additive, but any third-party store implementation (we ship
  `NetworkxStore` + `Neo4jStore`) will need to adopt it. No
  existing CI tests fail — no test implements `GraphStore`
  outside the shipped backends.

## [0.3.0] - 2026-10-06 - UX unblockers

Four UX fixes surfaced by real-world testing after 0.2.0: PDF
ingest (sovereign + BRIDGE paths), CLI state persistence between
`ingest` and `query`, actionable timeouts on Ollama, and the
schema-strict error contract parallel to the planner's. First
release where "quick start just works" on both `pip install
enclave-ontos` + an `ingest; query` pair AND real-world PDFs.

### Added
- **`LlamaParsePdfConnector` (BRIDGE)** — ingest PDFs via LlamaCloud's
  hosted vision API. Handles both text-based and scanned/image PDFs
  that pure-text parsers cannot read. `pip install 'enclave-ontos[llama]'`
  pulls the dep; `ontos ingest --source-dir corpus/ --pdf-backend llamaparse`
  routes PDFs through the connector. First connector to lift the
  `.txt`/`.md` restriction. Closes #28.
- **`MultiConnector`** — composes multiple sub-connectors behind one
  Connector-shaped seam. The CLI uses it to fan a mixed-type directory
  (`.txt` + `.md` + `.pdf`) into the right per-type sub-connectors in
  a single `ontos ingest` invocation. Pattern mirrors `CascadeResolver`.
- **`ontos ingest --pdf-backend`** CLI flag (choices: `llamaparse`;
  future-additive). Required when the source directory contains `.pdf`
  files; omit for pure `.txt`/`.md` ingest. Fail-loud if PDFs are
  present but the flag is unset — the pre-0.3.0 silent skip was the
  #28 UX bug.
- **`ontos ingest --llama-api-key-env`** CLI flag (default:
  `LLAMA_CLOUD_API_KEY`) — names the env var holding the LlamaCloud
  key. Keeps the key out of command-line / audit records.
- First-use `structlog.warning` emitted whenever
  `LlamaParsePdfConnector` is constructed: *"sends PDF bytes to
  api.cloud.llamaindex.ai — BRIDGE connector, not sovereignty-safe."*
  One line per process so compliance reviewers see it in `kubectl logs`.

### Changed
- `llama` extra now pulls `llama-cloud-services>=0.2` instead of the
  obsolete `llama-index` + `llama-index-graph-stores-neo4j` pins
  (dead weight from an abandoned PropertyGraphIndex design).

### Fixed
- `#30` — `httpx.ReadTimeout` from the Ollama backend no longer
  escapes as a raw stack trace to the CLI. The operator sees a
  clean `ExtractionError: Ollama did not respond within 60.0s
  (http://localhost:11434/api/chat). Pass --ollama-timeout
  <seconds> to raise it, warm the model first (ollama run
  <model>), or try a shorter document.` This was the UX issue
  that broke the #28 real-PDF smoke test.
- `LlmExtractor.extract` now wraps unexpected backend exceptions
  as `ExtractionError` (parallels `LlmPlanner.plan`'s existing
  wrap). Pre-#30, any non-`ExtractionError` from
  `structured_extract` propagated raw.
- `#29` — CLI default `NetworkxStore` no longer loses facts between
  `ontos ingest` and `ontos query` invocations. Facts now persist to
  `~/.ontos/dev-store.pkl` by default; override via `--storage-path
  PATH` or `ONTOS_STORAGE_PATH`. Pass `--storage-path ""` for explicit
  in-memory (ephemeral) mode. Operators who stay ephemeral see a loud
  stderr warning naming the data-loss consequence. Format is
  Python-pickle, dev-only — regulated deploys still use the Neo4j
  backend.

### Added — sovereign PDF ingest (#39)
- **`PypdfConnector`** — in-VPC, text-only PDF ingest via local
  `pypdf`. Zero network calls. Closes the sovereignty gap left
  open by #28's `LlamaParsePdfConnector` (BRIDGE); the pair makes
  the operator's compliance posture an explicit choice.
- **`pdf` extra** pulling `pypdf>=4.0`. Install with
  `pip install 'enclave-ontos[pdf]'`.
- **`ontos ingest --pdf-backend pypdf`** CLI dispatch alongside
  the existing `llamaparse` option. Fails loud on 0-char output
  (image-based PDF) with the exact message *"PypdfConnector got
  zero characters from X. The PDF is likely image-based; use
  --pdf-backend llamaparse for vision-based parsing."* — points
  operators at the complementary BRIDGE connector when their
  content actually needs it.
- `--pdf-backend` help text + the "PDFs found but --pdf-backend
  not set" error now list both choices with their sovereignty
  posture called out.

### Added — Ollama timeout UX (#30)
- `OllamaTimeoutError` typed exception in `ontos.llm` — the backend
  raises it when a request exceeds the configured `timeout_s`.
  Translated into `ExtractionError` / `PlannerError` by the extractor
  / planner so the operator sees an actionable message naming the
  `--ollama-timeout` knob instead of a raw httpx stack trace.
- `ontos ingest --ollama-timeout SECONDS` and `ontos query
  --ollama-timeout SECONDS` (default 60). Long docs or cold-start
  model loads may need 180–300.

### Added — storage persistence (#29)
- `NetworkxStore(path=...)` — optional persistence to a local pickle
  file. Load on construct, atomic save on `close()` (write to `.tmp`
  then `replace`), magic-header + schema version
  (`b"ONTOS-NX-STORE-V1\n"`) so a format change fails loud instead of
  silently resetting state. Zero-arg `NetworkxStore()` still means
  in-memory — no breaking change for the 55+ existing call sites.
- `StorageError` on `ontos.storage.base` — raised when a store cannot
  load, persist, or recover state (missing magic header, corrupt
  payload, unrecognised payload shape). Reusable by future
  file-backed backends.
- `--storage-path PATH` CLI flag on `ontos ingest`, `ontos query`,
  `ontos serve`.
- `ONTOS_STORAGE_PATH` env var on `RuntimeConfig`.
- `ontos ingest` now prints `facts persisted to <path>` after a
  successful run so operators see where their data went.

### Known caveats
- `LlamaParsePdfConnector` is BRIDGE-only — sends PDF bytes to
  `api.cloud.llamaindex.ai`. #39 tracks the sovereign `pypdf` in-VPC
  path for text-based PDFs (0.3.x follow-up).
- No native OCR path yet — scanned PDFs require LlamaParse (BRIDGE).
  A local Tesseract-based path is a potential follow-up if operators
  ask.

### Numbers
- **384 unit + compliance tests pass** (up from 281 at 0.2.0).
  Breakdown by PR: #40 +33 (PDF ingest), #41 +31 (persistence),
  #42 +9 (Ollama timeout), #43 +18 (sovereign pypdf).
- `ruff` + `ruff format --check` + `mypy --strict ontos` all clean.

## [0.2.0] - 2026-10-01 - correctness and vertical content

Four externally-reported bug fixes, the fintech + pharma vertical
ontologies with sample corpora and graded questions, and the
compliance posture now hardened against bitemporal drift and
permission-aware traversal edge cases.

### Added
- **Fintech + pharma vertical ontologies** — `docs/ontology/examples/fintech.yaml`
  (SEC 10-K structure + SR 11-7 model-risk vocabulary) and
  `docs/ontology/examples/pharma.yaml` (ClinicalTrials.gov +
  FDA submission ladder + ICH E6 GCP + GxP). ~15-16 entities,
  22-25 relations, 22-25 patterns each; cardinality tuned from
  real corporate / clinical reality.
- **10 synthetic sample documents** under `docs/ontology/examples/fintech-corpus/`
  and `pharma-corpus/` — all carry a `SYNTHETIC DEMONSTRATION DOCUMENT`
  marker so a swap for a real filing fails CI.
- **40 graded natural-language questions** (20 per vertical) with
  expected multi-hop path shapes, expected source documents, and
  expected answer entities. Static-validation harness pins every
  hop against the ontology and every entity against the corpus.
- **`SupersessionPolicy` Protocol + `CardinalitySupersessionPolicy`
  default** — closes conflicting active facts at ingest when the
  ontology's cardinality says the relation allows at most one object
  per subject. Same-ACL scope only. Idempotent on same-source
  re-ingest; preserves second-source corroboration.
- **`IngestReport.facts_superseded`, `facts_reaffirmed`,
  `facts_historical`, `supersession_records`** — audit visibility
  for every supersession decision the pipeline made.
- **Backfill handling** — new fact whose `t_valid` precedes an
  existing active fact is written pre-closed with `t_invalid`
  pointing at the newer active fact; the current fact stays active.
- **Direction-aware graph traversal** — executor now honors
  `TraversalStep.direction` (`in` / `out` / `both`); both
  NetworkxStore and Neo4jStore implement all three. Inverse queries
  (`Who works at Acme?`) work for the first time.
- **Seed-id resolution fallback chain** on `SeedByEntity` —
  exact match → type-suffix strip (`"Alice (Person)"` → `"Alice"`)
  → keyword search with ambiguity guard. Every resolution emits
  an operator-visible structlog warning.
- **Plan canonicalization** — `Plan.build()` drops
  consecutive-duplicate `TraversalStep`s with first-occurrence
  order preserved. Non-adjacent repeats pass through unchanged.
- **CI/CD polish** — Claude PR review action, PR review sandbox
  isolated from the review credential, PR comment dedup.

### Fixed
- `#16` — planner-emitted `(Type)` suffix on `SeedByEntity` no longer
  returns zero hits. Executor resolves via type-suffix strip or
  keyword search; refuses to guess on ambiguous substring matches.
- `#17` — inverse queries (`Who works at X?`) now return results.
  `TraversalStep.direction="in"` and `"both"` are honored by the
  executor and both store backends.
- `#18` — LLM planner's non-deterministic duplicate
  `TraversalStep`s are canonicalized at `Plan.build()`. Audit
  records show the canonical plan the executor actually ran.
- `#21` — conflicting facts at ingest now trigger supersession.
  `David Lee works_at Beta Systems` followed by `David Lee works_at
  Acme Corp` closes the Beta fact (`t_invalid` set, `superseded_by`
  pointing at Acme) instead of leaving both active. Bitemporal
  `as_of` queries return the correct historical answer.

### Compliance
- New gate-blocking suite under `tests/compliance/`:
  `test_seed_resolution_acl_leak.py`,
  `test_supersession_compliance.py`,
  `test_traversal_direction_security.py`. All three cover ACL
  isolation, bitemporal correctness, and the invariants a regulated
  buyer evaluates against during due diligence.
- `IngestPipeline` now requires `ontology`; default supersession is
  active unless the operator explicitly passes `NullSupersessionPolicy()`.
  Compliance-first default; no silent opt-out.

### Changed — API surface
- `IngestPipeline.__init__` now requires `ontology: Ontology`
  (was absent) and accepts optional `supersession: SupersessionPolicy`.
- `SeedByEntity.entity_id` is now resolved by the executor; direct
  consumers of `plan.steps` are unaffected.
- `TraversalStep.direction` is now consumed by the executor
  (previously ignored, effectively always `"out"`).

### Known caveats carried from 0.1.0 (still true in 0.2.0)
- `OpenAIBackend` is BRIDGE-only — violates sovereignty. Use
  `OllamaBackend` for regulated deploys.
- `SlackConnector` is a placeholder.
- Entity resolution ships the Rules tier only.
- No Prometheus / OTel emission.
- Single-arch amd64 image.

### Known 0.2.0 limitations (tracked for 0.3.0)
- `#28` CLI does not accept PDF files — `_read_source_dir` filters
  to `.txt / .md`.
- `#29` CLI default `storage_backend=networkx` loses facts between
  `ontos ingest` and `ontos query` invocations.
- `#30` No CLI flag to tune the Ollama timeout; cold-start on large
  docs can hit `httpx.ReadTimeout`.

### Numbers
- 281 unit + compliance tests pass (up from 183).
- 47 integration tests pass against real Neo4j 5.24 via
  testcontainers.
- `ruff` + `ruff format --check` + `mypy --strict ontos` all clean.

## [0.1.0] - 2026-09-26 - first public release

First tagged release. Encompasses milestones M0 → M5 from the design plan.
The runtime works end-to-end: ingest a directory of text files via
`ontos ingest`, query it via `ontos query "..."` or the `ask` MCP tool,
verify the audit chain via `ontos audit verify`.

### Added
- **M0 scaffold** — FastMCP server; immutable bitemporal `Fact` model;
  hash-chained in-memory Article-12 audit emitter; permission-aware
  traversal in the NetworkX dev store; Docker + docker-compose scaffold.
- **M1 storage + extraction** — `Extractor` Protocol as the Scribe-drop-in
  boundary; `Neo4jStore` with bitemporal + permission-aware Cypher;
  ontology loader (YAML) with referential integrity + cardinality;
  `LlmExtractor` (schema-strict, provenance-first, loud-on-empty).
- **M2 authz + persistent audit** — OpenFGA-shaped `AuthzBackend` with
  in-memory + OpenFGA implementations; `PostgresAuditEmitter` with
  hash-chained rows + `verify_chain_async` + retention pruning.
- **M3 planner/executor split** — typed `Plan` model validated against
  ontology; `DeterministicExecutor` with PPR (HippoRAG-style) +
  PathRAG-style flow pruning; new `ask` MCP tool that captures the
  Plan JSON in the Article-12 audit for reproducibility.
- **M3.d benchmark harness** — non-gate regression-tracking harness
  reporting recall@k, precision@k, latency percentiles.
- **M4 fabric completion** — `ExactMatchResolver` (Rules tier) +
  `CascadeResolver` chaining tiers with merge lineage preserved;
  `Connector` Protocol + `TextConnector` + Slack placeholder; Helm
  chart with deny-egress NetworkPolicy + KMS-fed Secrets + read-only
  root FS.
- **M5 usability** — `IngestPipeline` stitching Connector → Extractor →
  Resolver → Store; `OllamaBackend` (sovereignty default) and
  `OpenAIBackend` (bridge) satisfying both `LLMBackend` and
  `LLMPlannerBackend`; `ontos` CLI (`serve`, `ingest`, `query`,
  `audit verify`).
- **CI + release plumbing** — `ruff` + `mypy --strict` + `pytest` gate
  every PR; `helm lint` + `helm template` gate the chart on every PR;
  this release cuts through PyPI trusted publishing + GHCR image via
  the new release workflow.

### Known caveats
- `OpenAIBackend` is BRIDGE-only — sends prompts to `api.openai.com`
  and violates the in-VPC sovereignty promise. Use `OllamaBackend`
  (local) for regulated deploys. Enclave Scribe will replace both once
  its benchmarks pass current frontier models.
- `SlackConnector` is a placeholder; real Slack lands with per-tenant
  onboarding.
- Entity resolution ships the Rules tier only; ML + LLM tiers plug in
  through the same `Resolver` Protocol when we have real corpora at
  the >1M-record scale.
- No dashboards / Prometheus / OTel emission yet.

## [0.0.1] - 2026-09-25 - pre-alpha scaffold

Initial repository scaffold — never published; served as the M0 baseline
before the milestone plan started shipping.

- FastMCP server with `search / traverse / explain / provenance / audit_lookup` tools
- Immutable, bitemporal `Fact` model
- Hash-chained in-memory Article-12 audit emitter
- Permission-aware traversal in the NetworkX dev store
- Docker + docker-compose scaffold
