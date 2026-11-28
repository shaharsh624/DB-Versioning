# PostgreSQL Database Version Control --- Project Plan

**Status:** Architecture proposal / technical feasibility plan\
**Initial target:** PostgreSQL\
**Primary workflow:** Git-like commits, branches, diffs, merges,
checkout and restore\
**Compatibility goal:** Support existing PostgreSQL projects without
requiring application-schema redesign.

------------------------------------------------------------------------

## 1. Product vision

Build a version-control system for PostgreSQL databases. Developers
should be able to:

-   Initialize version control for an existing PostgreSQL database.
-   Commit a complete logical database state (schema and data).
-   Inspect commit history and compare any two commits.
-   Create branches and work in isolated database environments.
-   Merge branches using three-way merge semantics.
-   Detect and resolve schema, data, primary-key and foreign-key
    conflicts.
-   Restore any retained commit into a separate database.
-   Clone a repository and reconstruct the selected commit without
    replaying every historical commit.

The product should behave like Git conceptually, but it must understand
relational data, PostgreSQL schema objects, constraints, sequences and
dependencies.

### Core design principle

**Every commit represents a complete, independently identifiable logical
database state.** Storage may reuse immutable objects from earlier
commits, but checkout of a commit must not require replaying the entire
commit history.

------------------------------------------------------------------------

## 2. Product principles and non-goals

### Principles

1.  Existing PostgreSQL databases must be supported.
2.  Do not force users to change integer primary keys to UUIDs.
3.  Recommend UUID primary keys for new projects where practical.
4.  Keep application schema separate from version-control metadata by
    default.
5.  Keep commits and stored objects immutable.
6.  Treat branches as mutable references to immutable commits.
7.  Preserve relational integrity during restore and merge.
8.  Make unsupported or ambiguous cases explicit; never silently guess.
9.  Default restore and merge operations to isolated working databases.
10. Separate logical record identity from a row's physical PostgreSQL
    primary key.

### Initial non-goals

Do not initially attempt to:

-   Replace PostgreSQL or build a new database engine.
-   Support every PostgreSQL extension and specialized object.
-   Provide real-time, zero-lag replication of all database activity.
-   Implement a general-purpose distributed transaction system.
-   Guarantee automatic resolution of semantically ambiguous data
    conflicts.
-   Support arbitrary tables without primary keys with the same
    guarantees as keyed tables.

------------------------------------------------------------------------

## 3. Terminology

-   **Repository:** Version-control history and objects associated with
    a target database.
-   **Commit:** Immutable reference to a complete logical database
    state.
-   **Branch:** Mutable name pointing to a commit.
-   **HEAD:** The currently selected branch or commit.
-   **Schema snapshot:** Normalized representation of supported
    PostgreSQL schema objects at a commit.
-   **Manifest:** Complete mapping of a database state to its schema and
    data objects.
-   **Object:** Immutable, content-addressed stored data, such as a
    table chunk or schema blob.
-   **Record identity:** Stable internal identity for a logical row,
    independent of its physical primary key when necessary.
-   **Diff:** Description of differences between two commits.
-   **Merge base:** Best common ancestor used for a three-way merge.
-   **Working database:** Isolated PostgreSQL database used for branch
    work, merge validation or restore.

------------------------------------------------------------------------

## 4. High-level architecture

Build the product as separable components.

### 4.1 Client layer

Start with a local CLI. Add a REST API and web interface only after core
semantics are proven.

Example proposed commands:

``` bash
pgv init
pgv status
pgv commit -m "Add customer email"
pgv log
pgv diff main
pgv branch feature/customer-email
pgv checkout feature/customer-email
pgv merge feature/customer-email
pgv restore <commit-id> --database restored_db
```

`pgv` is a proposed command name, not an existing dependency.

### 4.2 Core version-control engine

Responsibilities:

-   Repository initialization and configuration.
-   Commit creation and immutable commit metadata.
-   Branch and tag references.
-   Commit ancestry and merge-base calculation.
-   Manifest creation and lookup.
-   Object storage and deduplication.
-   Diff orchestration.
-   Merge orchestration.
-   Garbage collection and reachability analysis.

### 4.3 PostgreSQL adapter

Responsibilities:

-   Connection and database inspection.
-   Schema introspection through PostgreSQL catalogs.
-   Consistent data capture.
-   Deterministic row ordering and chunk creation.
-   Sequence state capture.
-   Schema and data restoration.
-   Constraint and dependency validation.
-   Sequence synchronization after restore and merge.

Use PostgreSQL catalogs such as `pg_class`, `pg_attribute`,
`pg_constraint`, `pg_index`, `pg_type`, `pg_proc` and `pg_depend` as
needed. `pg_dump` can be used as a reference/export mechanism, but raw
dump text should not be the sole internal model.

### 4.4 Identity engine

Responsibilities:

-   Establish stable identities for existing rows.
-   Preserve identities across commits and branches.
-   Distinguish independently created rows that happen to have the same
    integer PK.
-   Map logical record identities to physical primary keys per commit.
-   Produce PK remapping plans during merges.
-   Rewrite references using foreign-key metadata.
-   Track deletions as tombstones in version history.

### 4.5 Storage layer

Responsibilities:

-   Store immutable schema objects, data chunks, manifests and commits.
-   Address objects by content hash (e.g. SHA-256).
-   Reuse unchanged objects across commits and branches.
-   Verify object integrity.
-   Support local filesystem initially and an object-storage backend
    later.

### 4.6 Metadata store

Use a separate metadata PostgreSQL database initially, or a clearly
isolated metadata schema/database with independent lifecycle and
backups. Do not rely on metadata stored only inside the target database
being versioned.

------------------------------------------------------------------------

## 5. Commit and storage model

### 5.1 Commit represents a complete state

A commit should include or reference:

-   Commit ID.
-   Repository ID.
-   Parent commit ID(s); merge commits have two parents.
-   Author and timestamp.
-   Commit message.
-   Schema snapshot hash.
-   Data manifest hash.
-   Format/version metadata.
-   Optional diff reference for convenience.

Commit objects are immutable. A branch reference moves to a new commit;
old commits are not edited.

### 5.2 Hybrid storage strategy

Recommended foundation:

1.  **Complete normalized schema snapshot per commit.**
2.  **Complete logical data manifest per commit.**
3.  **Immutable content-addressed data chunks.**
4.  **Deduplication by object hash.**
5.  **Optional row-level diffs stored separately** for review, history
    and merge.
6.  **Optional generated SQL migrations/export scripts** for developer
    inspection and deployment.
7.  Checkpoints only if later measurement demonstrates a need; they are
    not required for correctness when each commit has a complete
    manifest.

The manifest is authoritative. Diffs are derived/auxiliary information
and must not be the only source required to reconstruct a commit.

### 5.3 Why not store only SQL scripts?

SQL scripts are useful for export and schema migration workflows, but
are not a sufficient internal representation for general data
versioning:

-   DML can depend on the previous state.
-   SQL text is not a canonical logical representation.
-   Statements may not be reversible.
-   SQL replay chains become longer over time.
-   SQL alone does not provide stable row identity or merge semantics.

Use structured internal schema and data representations. Generate SQL
and COPY operations for restoration/export.

### 5.4 Data chunking and deduplication

A table can be divided into deterministic chunks. Each chunk is
serialized canonically and hashed.

A manifest maps tables/buckets to object hashes. If a chunk is
unchanged, a new commit reuses the old object.

For the MVP, evaluate deterministic primary-key-based buckets:

-   Use stable key encoding and deterministic sorting.
-   Consider a fixed number of hash buckets based on primary key.
-   Avoid relying on physical row order or `ctid`.
-   Avoid simple positional chunks that cause cascading changes after
    inserts near the beginning.
-   Measure chunk size, hashing cost and changed-object ratio.

Content-addressed storage is not automatically efficient if chunk
boundaries are poor. Benchmark it with realistic data and workloads.

### 5.5 Serialization

Do not assume JSON is a safe universal representation for PostgreSQL
values.

Define a canonical serialization format with explicit handling for:

-   NULL and type identity.
-   NUMERIC precision and scale.
-   TIMESTAMP/TIMESTAMPTZ and timezone semantics.
-   JSON/JSONB.
-   BYTEA.
-   Arrays and composite values.
-   Enums and domains.
-   UUID.
-   Special floating-point values.
-   Custom types and extension types.

For the MVP, document supported types and fail clearly for unsupported
types. PostgreSQL binary COPY can be evaluated for efficient
capture/restore, but its format/version compatibility must be
considered. A stable canonical internal encoding may be preferable for
long-lived objects.

------------------------------------------------------------------------

## 6. Clone, checkout and restore

Cloning and checkout are separate operations.

### Full clone

-   Fetch repository metadata and commit history.
-   Fetch the data objects needed for the selected checkout.
-   Reconstruct the selected commit into a local PostgreSQL database.

### Checkout latest commit

For a branch pointing to C7:

1.  Resolve branch HEAD to C7.
2.  Read C7 commit metadata.
3.  Read C7 schema snapshot.
4.  Read C7 manifest.
5.  Fetch every referenced object not already local.
6.  Create an isolated target database.
7.  Create schema objects in dependency order.
8.  Load table data, preferably with COPY.
9.  Restore sequence states and relevant metadata.
10. Validate constraints and compare reconstructed logical hashes.
11. Mark checkout successful.

No need to replay C1 through C6.

### Historical checkout

The same process applies to any commit. Its manifest identifies the full
logical state, regardless of how many commits precede it.

### Shallow/partial clone (later)

Support fetching limited history and fetching older objects on demand.
Clearly distinguish commit metadata availability from data-object
availability.

### Restore safety

-   Restore into a new database by default.
-   Never overwrite production silently.
-   Verify object hashes before use.
-   Do not publish a checkout as successful until validation passes.

------------------------------------------------------------------------

## 7. Record identity and integer primary key compatibility

This is a central requirement because existing projects commonly use
`SERIAL`, `BIGSERIAL` or `GENERATED ... AS IDENTITY`.

### 7.1 Separate logical identity from physical primary key

A logical record identity identifies the same record across commits and
branches. A physical primary key is the key stored in the user's
PostgreSQL table.

For new UUID-PK projects, the native UUID can usually serve as the
record identity.

For existing integer-PK projects, maintain an external UUID identity
registry in version-control metadata. Do not add columns to application
tables by default.

Conceptual metadata:

``` sql
CREATE TABLE vc_records (
    record_uuid UUID PRIMARY KEY,
    repository_id UUID NOT NULL,
    table_id TEXT NOT NULL,
    created_in_commit TEXT,
    deleted_in_commit TEXT
);

CREATE TABLE vc_record_versions (
    commit_id TEXT NOT NULL,
    record_uuid UUID NOT NULL,
    primary_key JSONB NOT NULL,
    PRIMARY KEY (commit_id, record_uuid)
);
```

This is a starting model, not a complete production schema. Add
repository scoping, foreign keys, indexes, format versions and
appropriate uniqueness constraints.

### 7.2 Initial repository initialization

For each supported table:

1.  Inspect primary key definition.
2.  Read existing rows from a consistent snapshot.
3.  Assign a stable internal UUID to each row.
4.  Store mapping between record UUID and physical PK.
5.  Capture baseline schema and data.
6.  Commit initial state.

Composite primary keys can be represented as structured JSON key values
in the registry.

### 7.3 Branch-created records

If branches A and B both independently insert a row and PostgreSQL
assigns integer PK `8`, these are two different logical records.

Example:

  Branch     Physical PK Record UUID
  -------- ------------- -------------
  A                    8 UUID-A
  B                    8 UUID-B

The UUIDs distinguish the logical records.

### 7.4 Merge remapping

If A has already merged and B is merged next:

1.  Compare B against the common ancestor.
2.  Identify B's newly created logical records.
3.  Compare physical PKs with the target state.
4.  Allocate fresh target-side integer IDs for colliding records.
5.  Build a mapping from incoming logical identity to new physical PK.
6.  Rewrite all incoming foreign-key references to those records.
7.  Insert records in dependency order.
8.  Validate constraints.
9.  Synchronize sequences.
10. Publish the merge commit only after successful validation.

Do not blindly replace every occurrence of integer `8`. Rewrite only
references known through schema foreign-key relationships and record
identity mappings.

### 7.5 Sequence behavior

Preserve normal PostgreSQL sequence semantics:

-   `nextval()` values are not rolled back with a transaction.
-   Deleting a row does not normally cause its generated ID to be
    reused.
-   Sequence gaps are normal.
-   Explicitly inserted IDs do not automatically advance the sequence.
-   After merge/restore, synchronize owned sequences/identity generators
    to a safe next value based on current state and captured sequence
    metadata.

Never treat sequence values alone as record identities.

### 7.6 Detecting row identity reliably

An external registry populated from snapshots has a limitation: if a row
is deleted and another row is inserted with the same PK between
observations, a snapshot-only system may not know whether it is the same
logical row or a replacement.

Possible stronger tracking modes:

-   Optional triggers to capture insert/update/delete and identity
    changes.
-   WAL/logical decoding to capture committed changes, with careful
    schema and replication-slot management.
-   Opt-in hidden UUID column added to each table.
-   Explicit user identity configuration.

Default external-registry mode must detect ambiguous cases and require
resolution rather than silently guessing.

For the MVP, require immutable primary keys for reliable operation.
Detect and flag PK changes. Support tables without PKs only with
explicitly limited guarantees.

------------------------------------------------------------------------

## 8. Branch model and working databases

Branches should be cheap references to commits, not copies of all stored
objects.

However, developers should work against isolated PostgreSQL databases or
environments.

Recommended workflow:

1.  Branch points to a commit.
2.  Create a working database from the branch commit (using
    manifest/object reuse to accelerate reconstruction).
3.  Developer connects to that isolated database normally.
4.  Commit captures its current logical state.
5.  Branch reference advances atomically to the new commit.

Do not have two branches modify the same live database. Isolation avoids
cross-branch interference and makes change capture and merge semantics
easier to reason about.

Future optimization may use PostgreSQL templates, storage snapshots,
copy-on-write filesystems or managed ephemeral environments, but do not
make these prerequisites for the first prototype.

------------------------------------------------------------------------

## 9. Diff engine

Support separate diff layers:

### Schema diff

Compare normalized schema object representations:

-   Tables and columns.
-   Types, defaults and nullability.
-   Primary and foreign keys.
-   Unique/check constraints.
-   Indexes.
-   Sequences/identity definitions.
-   Views and supported routines.

Generate human-readable summaries and SQL where safe.

### Data diff

Use logical record identity rather than physical PK alone.

Classify changes as:

-   Inserted record.
-   Deleted record (tombstone).
-   Updated record.
-   Changed columns.
-   PK remapping (where relevant).

For integer-PK projects, physical key collisions must not make
independently created records appear to be the same row.

### Diff persistence

Initially, calculate diffs from two complete manifests/snapshots when
requested. Add persisted row-level diffs as a cache/optimization after
measuring performance. Persisted diffs must be verifiable against the
authoritative states.

------------------------------------------------------------------------

## 10. Merge engine

Use three-way merge:

-   Base: common ancestor.
-   Ours: target branch.
-   Theirs: source branch.

### Schema merge

-   Merge independent object changes where dependencies permit.
-   Detect incompatible changes to the same object.
-   Respect dependency ordering.
-   Flag unsupported objects and ambiguous changes.
-   Validate by applying to an isolated database.

### Data merge

Use logical record identity:

-   Unchanged on one side, changed on the other: accept changed side.
-   Changed differently on both sides: conflict.
-   Deleted on one side, modified on the other: delete/modify conflict.
-   Independently inserted records: preserve both, even if integer PKs
    collide.
-   Same logical record independently changed: perform field-level
    comparison where safe; otherwise conflict.

### Referential integrity

Build an FK dependency graph. Apply parent rows before child rows, and
handle deletions in reverse dependency order where needed.

For remapped integer PKs, update child references using the logical
identity mapping. Validate all FK, unique, check and not-null
constraints before merge publication.

### Merge commit

A successful merge creates a new immutable commit with two parents.
Update the target branch reference using an atomic compare-and-swap or
equivalent optimistic concurrency check.

------------------------------------------------------------------------

## 11. PostgreSQL capture consistency and operational safety

A commit must represent a consistent database state.

For a single capture transaction, use a read-only `REPEATABLE READ`
snapshot. If parallel readers are needed, evaluate exported PostgreSQL
snapshots and ensure all readers use the same snapshot.

Long-running snapshots can delay vacuum cleanup. Add:

-   Capture duration limits.
-   Progress reporting.
-   Cancellation.
-   Monitoring and warnings.
-   Size estimates.
-   A strategy for large tables.

Write objects durably before publishing a commit or moving a branch
reference. If a process crashes mid-commit, orphaned unreferenced
objects may remain, but no visible branch should point to an incomplete
commit.

Be careful with operations that cannot be rolled back like ordinary
transactional DDL. Validate restore/merge operations in disposable
databases.

------------------------------------------------------------------------

## 12. Security and data protection

Database snapshots may contain credentials, personal data and secrets.

Minimum requirements:

-   Encrypt stored objects at rest where appropriate.
-   Secure connections to PostgreSQL.
-   Restrict repository and object access.
-   Avoid logging row contents or secrets.
-   Provide retention and deletion policies.
-   Support excluding or masking selected columns/tables where
    appropriate, while making clear that exclusions affect
    reconstruction fidelity.
-   Protect metadata and object storage independently from target
    database lifecycle.
-   Never expose production credentials in repository metadata.

------------------------------------------------------------------------

## 13. MVP scope

### Phase 0 --- Technical feasibility spike

Prove these before building a large product:

1.  Capture a consistent PostgreSQL database snapshot.
2.  Restore it into a clean database.
3.  Verify logical schema and data equivalence.
4.  Demonstrate integer-PK collision handling across two branches.
5.  Verify FK remapping.
6.  Measure storage deduplication after small and large changes.

### Phase 1 --- Local snapshot and history MVP

-   `init`
-   Schema inspection and normalized snapshot.
-   Table data capture for supported types and tables with PKs.
-   Content-addressed objects and complete manifests.
-   `commit`, `log`, `status`.
-   `restore` to a separate database.
-   Object integrity verification.

### Phase 2 --- Diff and branches

-   Schema diff.
-   Data diff by record identity.
-   Branch references.
-   Isolated working databases.
-   Checkout and branch switching.
-   Basic identity registry lifecycle.

### Phase 3 --- Merge

-   Common ancestor calculation.
-   Three-way schema and data merge.
-   Integer PK collision detection and remapping.
-   FK rewrite.
-   Sequence synchronization.
-   Conflict reporting and resolution.
-   Two-parent merge commits.
-   Isolated validation before publishing.

### Phase 4 --- Reliability and scale

-   Crash recovery.
-   Garbage collection by object reachability.
-   Large-table chunking benchmarks.
-   More PostgreSQL types and schema objects.
-   Optional trigger/logical-decoding identity tracking.
-   Remote repositories and partial clone.

### Phase 5 --- Product interface

-   REST API.
-   Web UI for commit history, schema/data diffs and conflicts.
-   Collaboration and permissions.
-   CI/CD integrations.
-   Remote object storage.

------------------------------------------------------------------------

## 14. Suggested technology stack

  Area                     Initial choice
  ------------------------ -------------------------------------------------
  Language                 Python
  CLI                      Typer
  PostgreSQL driver        psycopg 3
  API (later)              FastAPI
  Metadata                 PostgreSQL
  Schema inspection        PostgreSQL catalogs; pg_dump as supporting tool
  Data capture             Consistent reads and COPY
  Object hash              SHA-256
  Local storage            Filesystem
  Remote storage (later)   S3-compatible object storage
  Testing                  pytest + disposable PostgreSQL instances
  Packaging                pyproject.toml

Keep core logic independent of CLI/API and storage backend.

------------------------------------------------------------------------

## 15. Suggested project structure

``` text
pgv/
├── cli/
│   ├── commands.py
│   └── output.py
├── core/
│   ├── repository.py
│   ├── commits.py
│   ├── refs.py
│   ├── manifests.py
│   ├── objects.py
│   └── ancestry.py
├── postgres/
│   ├── connection.py
│   ├── catalog.py
│   ├── snapshot.py
│   ├── serialization.py
│   ├── schema_diff.py
│   ├── data_diff.py
│   ├── restore.py
│   └── sequences.py
├── identity/
│   ├── registry.py
│   ├── reconciliation.py
│   ├── mapping.py
│   └── remapping.py
├── merge/
│   ├── base.py
│   ├── schema_merge.py
│   ├── data_merge.py
│   ├── foreign_keys.py
│   ├── conflicts.py
│   └── validation.py
├── storage/
│   ├── local.py
│   ├── object_store.py
│   └── garbage_collection.py
└── tests/
    ├── test_snapshot_restore.py
    ├── test_object_deduplication.py
    ├── test_identity.py
    ├── test_integer_pk_merge.py
    ├── test_fk_remapping.py
    ├── test_schema_merge.py
    └── test_recovery.py
```

------------------------------------------------------------------------

## 16. Acceptance criteria for the first meaningful prototype

The prototype is useful when it can demonstrate all of the following:

1.  Initialize version control on an existing PostgreSQL database
    without changing application tables.
2.  Capture a complete logical state and restore it into a clean
    database.
3.  Create at least three commits without storing duplicate unchanged
    chunks.
4.  Checkout any retained commit without replaying all prior commits.
5.  Show schema and row-level data differences.
6.  Create two isolated branches from the same base.
7.  Have both branches insert different records that receive the same
    integer PK.
8.  Merge both branches without losing either record.
9.  Correctly remap all affected foreign keys.
10. Preserve references to pre-existing records.
11. Synchronize sequences safely after merge/restore.
12. Detect ambiguous identity cases rather than guessing.
13. Verify constraints and logical state before publishing a merge
    commit.

------------------------------------------------------------------------

## 17. Key open technical questions

Resolve these through small experiments rather than premature
abstraction:

-   Canonical serialization for PostgreSQL types.
-   Stable chunking strategy and chunk sizing.
-   Identity tracking guarantees for snapshot-only versus trigger/WAL
    modes.
-   Handling composite keys and tables without primary keys.
-   Handling primary-key updates.
-   Handling sequence ownership and explicit inserts.
-   Schema dependency ordering and unsupported object behavior.
-   Restore fidelity for extensions, roles, permissions and large
    objects.
-   Storage and performance benchmarks on realistic datasets.

------------------------------------------------------------------------

## 18. Recommended first implementation milestone

Do not begin with the web interface or a full merge engine.

Build a vertical proof of concept:

1.  Start PostgreSQL in Docker.
2.  Create `staff`, `patent`, `trademark` and `allocated_staff` tables
    with integer primary keys and foreign keys.
3.  Initialize the repository and identity registry.
4.  Capture commit C0.
5.  Create two isolated branch databases from C0.
6.  Insert different staff and allocation records in both branches,
    allowing the same generated integer IDs.
7.  Capture commits A1 and B1.
8.  Merge A1 and B1 using record UUID identity and PK/FK remapping.
9.  Verify all expected records and relationships.
10. Restore the merge commit into a fresh database and verify
    equivalence.

This experiment validates the most distinctive and risky part of the
design: Git-like branching and merging of relational data while
remaining compatible with existing integer-primary-key schemas.

------------------------------------------------------------------------

## 19. Design discussion record and rationale

This section records the discussions that led to the architecture so
future contributors can understand the reasoning, not just the final
decisions.

### 19.1 Scope: schema and data, not migrations alone

The project began with the question of whether a database could have
Git-like version control. We separated schema history, data history and
historical recovery. The scope was set to include both schema and actual
table data. This is why a migration-only approach is insufficient.

### 19.2 SQL scripts versus structured snapshots

We considered storing a full schema SQL file and INSERT scripts for
data. This is simple and useful for export, but SQL text is not a robust
canonical representation for diffs, stable row identity or merge.
Arbitrary DML can depend on previous state and may not be reversible.

**Decision:** structured normalized schema/data representations are
authoritative internally; generate SQL and COPY operations for
restoration and export.

### 19.3 Full snapshots versus diffs

We considered full snapshots, SQL diffs, row-level diffs, chunk-level
content-addressed storage and WAL/logical decoding.

A diff-only chain means a new developer checking out C7 may need to
restore C1 and replay C2 through C7. This is undesirable as histories
grow and makes checkout depend on every prior delta. A full physical
copy at every commit is simple but wastes storage.

**Decision:** each commit has a complete logical schema snapshot and
complete data manifest. Manifests reference immutable content-addressed
chunks, allowing unchanged data to be reused. Row-level diffs are
auxiliary for review and merge. WAL/logical decoding is deferred.

### 19.4 Seven-commit clone scenario

For a repository with C1--C7 on main, a new developer should resolve
HEAD to C7, read C7's manifest, fetch referenced objects and reconstruct
C7. They should not replay all seven commits. Historical commits should
be independently reconstructible in the same manner.

This is why clone metadata/history and checkout data-object fetching are
separate operations.

### 19.5 Relational branch merge scenario

We tested the architecture against two developers branching from the
same base, where both insert a Staff row and receive the same integer
PK, then create related allocation records. The branches also insert
records into separate Patent and Trademark tables.

Expected merged counts are Patent 45, Trademark 57, Staff 9 and
Allocated Staff 115.

The lesson: same integer PK in two branches does not necessarily
identify the same logical record. The merge engine must identify
independent inserts, remap colliding physical IDs and rewrite only their
dependent foreign keys.

### 19.6 UUID versus integer PK compatibility

UUIDs are recommended for new projects because independently generated
IDs practically avoid branch collisions. However, forcing all existing
users to migrate integer primary keys would make the product unsuitable
for many existing projects.

**Decision:** native UUID can be the logical identity for new UUID-PK
tables. Existing integer-PK tables retain their schema and use an
external UUID record-identity registry with commit-specific physical-PK
mappings. Composite keys use the same internal identity approach. Tables
without PKs have limited initial support.

### 19.7 Sequence semantics and record identity

A generated integer ID is not reused just because its row is deleted;
PostgreSQL sequences are non-transactional and gaps are normal. For
example, a generated ID 4 that is deleted is ordinarily followed by
generated ID 5.

However, explicit inserts and sequence resets can reuse keys, and
snapshot-only observation cannot always distinguish a delete/reinsert
from an update. The identity registry is therefore still necessary;
sequence values are not logical identities. Optional triggers or
WAL/logical decoding may provide stronger capture later.

### 19.8 Branch isolation

We prefer a separate working PostgreSQL database for each branch over
multiple developers modifying one shared database. This reduces
cross-branch interference and enables isolated merge validation.

### 19.9 Resulting design principle

The architecture is intended to provide snapshot-like checkout
semantics, deduplicated storage, and relationally correct Git-like
merges while remaining compatible with existing PostgreSQL schemas. Any
change to this direction should be evaluated against the scenarios
above, not just implementation convenience.
