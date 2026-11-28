# Claude Context --- PostgreSQL Database Version Control

This file is a working context brief for Claude Code. Read it before
making architectural or implementation changes. It summarizes the
product goal, decisions already discussed, important constraints,
terminology and recommended development order.

## 1. What we are building

We are exploring a Git-like version-control system for PostgreSQL
databases. It should version both schema and table data, and support:

-   `init`, `status`, `commit`, `log`
-   `branch`, `checkout`
-   schema and data `diff`
-   three-way `merge`
-   restore any retained commit
-   cloning a repository and reconstructing a selected commit
-   compatibility with existing PostgreSQL projects

The system is not a new database engine. It connects to ordinary
PostgreSQL databases and captures/reconstructs their logical state.

The most important product requirement is compatibility with existing
projects. Do not require users to redesign their application schema or
migrate all integer primary keys to UUIDs.

## 2. Decisions reached so far

### 2.1 Commit and storage model

A commit represents a **complete, independently identifiable logical
database state**.

Recommended storage foundation:

-   Complete normalized schema snapshot per commit.
-   Complete logical data manifest per commit.
-   Immutable, content-addressed data chunks.
-   Deduplicate unchanged chunks by content hash.
-   Optional row-level diffs for review, history and merge.
-   Optional generated SQL scripts for inspection/export.
-   Checkpoints are optional optimizations, not required for
    correctness.

The manifest is authoritative. Do not make a chain of SQL scripts or row
deltas the only way to reconstruct a commit.

### 2.2 Clone and checkout

Cloning and checkout are separate:

-   Clone fetches repository metadata/history and the objects needed for
    selected checkout.
-   Checkout reads the chosen commit's schema snapshot and complete
    manifest.
-   It fetches all referenced objects, creates an isolated PostgreSQL
    database, restores schema/data, restores sequence state, validates,
    and then marks checkout successful.

A developer checking out C7 must not have to replay C1 through C6. Any
retained commit should be independently reconstructible from its
manifest and referenced objects.

### 2.3 Schema representation

Use a normalized structured representation internally, not raw SQL text
as the only model. PostgreSQL catalogs can provide metadata. Generate
SQL for restore/export where appropriate. `pg_dump` may be used as a
supporting export/reference tool.

### 2.4 Data representation

Use canonical typed serialization and content-addressed chunks. Do not
assume arbitrary PostgreSQL values can safely be represented by naive
JSON.

Evaluate deterministic primary-key-based buckets/chunks. Do not rely on
`ctid`, physical row order or unstable positional chunks.

Support explicit PostgreSQL types and fail clearly for unsupported
types.

### 2.5 Branch isolation

Branches are references to commits. Developers should work against
separate/isolated PostgreSQL working databases, not one shared database.
This prevents cross-branch interference and makes merge semantics
tractable.

### 2.6 Identity and primary keys

This is a core architectural requirement.

**Separate logical record identity from physical PostgreSQL primary
key.**

-   New UUID-PK databases: native UUID can normally be the logical
    record identity.
-   Existing integer-PK databases: assign an internal UUID identity to
    each logical record and maintain the mapping outside the application
    schema by default.
-   Composite-PK tables: use internal UUID identities and store the
    physical composite key as structured metadata.
-   Tables without PKs: limited support initially; require an explicit
    strategy.
-   PK changes: detect and flag/reject initially rather than silently
    guessing.

A conceptual registry:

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

This is illustrative, not a finalized production schema. The registry
belongs in version-control metadata, not in the user's application
schema by default.

## 3. Integer primary key collision scenario

This scenario was discussed and must guide implementation.

Initial main branch:

-   Patent: 40 rows
-   Trademark: 50 rows
-   Staff: 7 rows
-   Allocated Staff: 80 rows

Two branches start from the same base.

Person A: - Inserts one Staff record; sequence gives ID 8. - Inserts
five Patents. - Inserts 15 Allocated Staff rows. - Allocations may
reference the new staff record or existing staff.

Person B: - Independently inserts one Staff record; sequence also gives
ID 8. - Inserts seven Trademarks. - Inserts 20 Allocated Staff rows. -
Allocations may reference the new staff record or existing staff.

Both branches work correctly in isolation, but integer PKs collide when
merged.

The correct behavior:

1.  Each independently created logical row has a different internal
    record UUID.
2.  When merging B after A, recognize that B's Staff ID 8 is a different
    logical record from A's Staff ID 8.
3.  Allocate a new target-side integer ID for B's record (e.g. 9).
4.  Build a mapping from B's logical record identity to the new physical
    ID.
5.  Rewrite only foreign keys that reference that logical record.
6.  Preserve references to common-base staff rows.
7.  Remap colliding IDs in Allocated Staff as needed.
8.  Insert in FK dependency order and validate all constraints.

Example:

Branch B: - Staff PK 8, identity UUID-E - Allocated Staff PK 81,
staff_id 8

After merge: - Staff PK 9, identity UUID-E - Allocated Staff gets a new
PK if required, and staff_id becomes 9.

**Never perform a blind global replacement of integer 8.** Rewrite using
record identities and FK metadata.

Final expected counts in the example: - Patent: 45 - Trademark: 57 -
Staff: 9 - Allocated Staff: 115

### Important sequence behavior

PostgreSQL sequences are not transactional in the same way as table
rows:

-   `nextval()` values are not rolled back.
-   Deleting a row does not normally cause the sequence-generated ID to
    be reused.
-   Sequence gaps are normal.
-   Explicit inserts do not automatically advance a sequence.
-   Restore/merge must capture and synchronize sequence/identity state
    safely.

If ID 4 is generated, deleted, then another normal sequence-generated
insert occurs, it should ordinarily get ID 5, not reuse 4. The
version-control system should preserve PostgreSQL sequence behavior.
Still, do not treat sequence values as logical record identities.

## 4. Important identity limitation

An external registry created from snapshots cannot always infer that a
row was deleted and another row inserted with the same PK between two
observations.

Example: - Row with PK 4 exists. - It is deleted. - Another row is
explicitly inserted with PK 4 before the next snapshot.

Snapshot-only comparison may not distinguish replacement from update.

Potential stronger tracking options: - Optional triggers to record
insert/update/delete. - WAL/logical decoding with replication slot
management. - Opt-in hidden UUID columns. - Explicit user-provided
identity configuration.

Default snapshot mode must flag ambiguous identity cases rather than
silently guess. Consider immutable PKs a requirement for reliable
initial support.

## 5. Merge semantics

Use three-way merge:

-   Base = common ancestor
-   Ours = target branch
-   Theirs = source branch

Data changes should be matched by logical record identity, not physical
integer PK alone.

Rules: - Unchanged on one side, changed on the other: accept the
change. - Both sides change the same logical record differently:
conflict or field-level merge if safe. - Delete vs modify: conflict. -
Independent inserts: preserve both, even if integer PKs collide. - For
integer collisions: allocate fresh physical IDs and rewrite FK
references using identity mappings.

Schema merge must understand dependencies and must validate the
resulting database in an isolated environment. A merge commit has two
parents.

Do not claim merges are atomic unless the implementation actually
provides that guarantee.

## 6. PostgreSQL consistency and safety

A commit must represent one consistent database state. Evaluate a
read-only `REPEATABLE READ` snapshot. If parallel readers are used, they
must share an exported snapshot.

Long snapshots can hold back vacuum cleanup; include time limits,
progress, cancellation and monitoring.

Persist all referenced objects before publishing a commit or moving a
branch pointer. A crash may leave unreachable objects, but no branch
should point to an incomplete commit.

Restore and merge into isolated databases by default. Validate schema,
data, constraints, sequences and logical hashes before success.

## 7. Suggested stack

-   Python
-   Typer CLI
-   psycopg 3
-   FastAPI later
-   PostgreSQL metadata store
-   Local filesystem object storage initially
-   SHA-256 content addressing
-   pytest and disposable PostgreSQL instances

Keep core logic independent from CLI/API and storage backend.

## 8. Suggested modules

``` text
pgv/
├── cli/
├── core/          # repository, commits, refs, manifests, objects, ancestry
├── postgres/      # connection, catalog, snapshot, serialization, diff, restore, sequences
├── identity/      # registry, reconciliation, mapping, remapping
├── merge/         # base, schema/data merge, FK rewriting, conflicts, validation
├── storage/       # local object store, garbage collection
└── tests/
```

## 9. Development order

Do not start with a web UI or advanced WAL engine.

### First proof of concept

1.  Run PostgreSQL in Docker.
2.  Create Staff, Patent, Trademark and Allocated Staff tables with
    integer PKs and FKs.
3.  Initialize version control and baseline identity registry.
4.  Capture initial commit C0.
5.  Create two isolated working databases from C0.
6.  Independently insert records so both branches generate the same
    integer IDs.
7.  Capture branch commits.
8.  Merge them using internal record UUIDs and PK/FK remapping.
9.  Verify expected row counts, relationships and sequence state.
10. Restore the merge commit into a fresh database and verify
    equivalence.

### Then implement

1.  Consistent schema/data snapshots.
2.  Canonical serialization and manifests.
3.  Content-addressed chunks and deduplication.
4.  Commit/log/status.
5.  Restore/checkout.
6.  Schema/data diff.
7.  Branches and isolated working databases.
8.  Identity lifecycle.
9.  Three-way merge and conflict resolution.
10. Crash safety, garbage collection and broader PostgreSQL support.

## 10. Claude Code working instructions

When implementing this project:

-   First inspect the current repository and report what exists; do not
    assume the codebase matches this plan.
-   Identify decisions that are not yet settled and propose small
    experiments.
-   Keep modules small and responsibilities explicit.
-   Add tests alongside each feature.
-   Use real PostgreSQL integration tests, not only mocks.
-   Do not silently implement unsupported PostgreSQL behavior.
-   Do not modify a user's application schema unless explicitly required
    and approved.
-   Do not use `ctid` or row position as durable identity.
-   Do not equate identical integer PKs across branches with identical
    logical records.
-   Never blindly rewrite FK values; use FK metadata and record identity
    mappings.
-   Preserve PostgreSQL sequence semantics.
-   Ensure commits are immutable and branch ref updates are
    concurrency-safe.
-   Make restore/merge safe by validating in isolated databases.
-   Explain trade-offs and update this context/plan when architecture
    decisions change.

## 11. Current architectural recommendation in one paragraph

Build a local-first PostgreSQL version-control engine in which each
immutable commit represents a complete logical state through a
normalized schema snapshot and complete data manifest. Store data in
immutable content-addressed chunks and deduplicate unchanged objects.
Keep row-level diffs as auxiliary metadata for review and merging.
Support existing integer-PK databases through an external UUID
record-identity registry and commit-specific physical-PK mappings;
during merges, allocate new integer IDs for colliding logical records
and rewrite only the corresponding foreign keys. Recommend native UUID
identities for new databases, but do not require them. Use isolated
working databases, three-way merges, explicit conflict handling,
sequence synchronization, and validation before publishing commits.

------------------------------------------------------------------------

## 12. Architecture discussion history and reasoning

This section records why the current decisions were made. Claude should
use it to understand the trade-offs and intent behind the architecture,
not just follow a list of requirements. These are the conclusions of the
design discussions so far; where a point is marked as an open question,
do not treat it as settled.

### 12.1 Starting question: can a database have Git-like version control?

The initial idea was a Git-like version-control system for databases. We
separated the problem into schema versioning, data versioning, and
historical recovery. The scope was explicitly chosen as **both schema
and data**, not schema migrations alone. PostgreSQL was selected as the
initial target, with commits, branches, diffs and merges as the primary
workflow.

### 12.2 Discussion: should a commit store complete SQL scripts?

We considered storing a complete `schema.sql` containing DDL and a
`data.sql` containing INSERT statements. This is attractive because it
is simple, inspectable and easy to execute against a clean database.

However, SQL text was not selected as the primary internal
representation because: - SQL text is not a robust canonical
representation of logical schema/data. - Large INSERT scripts can be
bulky. - Formatting or ordering differences can create noisy diffs. -
Arbitrary DML can depend on the previous state. - SQL scripts alone do
not provide stable row identity or safe merge semantics. - Scripts may
not be reversible or safe to replay.

**Decision:** use structured schema and data representations internally.
Generate SQL, DDL and COPY operations for restore/export where
appropriate. SQL scripts may be retained as useful human-readable
artifacts, but are not the only source of truth.

### 12.3 Discussion: how should differences between commits be stored?

We compared full snapshots, SQL/migration diffs, row-level before/after
diffs, content-addressed chunks, and WAL/logical-decoding style change
capture.

-   Full physical snapshots make checkout straightforward but duplicate
    large amounts of data.
-   Diff-only history saves space for small changes, but checkout
    requires replaying history and depends on every prior delta.
-   Row-level diffs are useful for reviewing and merging, but long delta
    chains are not ideal as the only reconstruction mechanism.
-   WAL/logical decoding may help continuous capture later, but adds
    replication-slot, retention, schema-change and operational
    complexity.
-   Content-addressed chunks can be reused across commits while each
    commit still describes a complete logical state.

**Decision:** use complete schema snapshots and complete data manifests
for each commit, with immutable content-addressed objects and
deduplication. Store row-level diffs as auxiliary information or
calculate them when needed. Add persisted diff caches only when
benchmarks justify them. Do not require replaying all previous commits
to checkout a selected commit.

### 12.4 Discussion: a new developer clones a repository with seven commits

We considered a team with C1 through C7 on `main`, where a new developer
clones the repository and wants the latest state.

Desired behavior: 1. Resolve `main` HEAD to C7. 2. Read C7's complete
schema snapshot and data manifest. 3. Fetch the objects referenced by
C7's manifest. 4. Reconstruct C7 in a local PostgreSQL database. 5. Do
not execute all changes from C1 through C7.

This clarified that **clone, fetch and checkout are different
operations**. Repository history metadata can be fetched separately from
the actual data objects needed for a selected checkout. A historical
commit such as C3 should be independently reconstructible in the same
way.

### 12.5 Discussion: a complete snapshot need not be a full physical copy

We distinguished: - Full physical snapshot: a separate copy of every
row/byte for every commit. - Full logical snapshot: a complete
description of the state, whose manifest can reference immutable objects
already stored by earlier commits.

The second was selected. If C2 changes only one users chunk, its
manifest can reference the new users chunk and reuse unchanged
products/orders chunks from C1.

This yields snapshot-like checkout semantics with storage closer to
unique content rather than database size multiplied by commit count.

Chunking remains an engineering decision to benchmark. Positional chunks
and `ctid` were rejected as durable identity strategies because inserts
or physical row movement can make them unstable. Deterministic
primary-key-based buckets/chunks are the initial direction to evaluate.

### 12.6 Discussion: relational branch merge with colliding integer IDs

We examined this concrete case:

Initial `main`: - Patent: 40 - Trademark: 50 - Staff: 7 - Allocated
Staff: 80

A and B branch from the same base.

Person A: - Creates one Staff row. - Creates five Patents. - Creates 15
Allocated Staff rows. - Allocation rows can reference the new staff or
existing staff.

Person B: - Creates one Staff row. - Creates seven Trademarks. - Creates
20 Allocated Staff rows. - Allocation rows can reference the new staff
or existing staff.

Both branches independently work, but their integer sequences can
generate the same IDs (for example, both create Staff ID 8 and
overlapping Allocated Staff IDs).

Expected final counts: - Patent: 45 - Trademark: 57 - Staff: 9 -
Allocated Staff: 115

The merge cannot just concatenate rows or compare primary-key values.
Same physical PK in two branches does not prove same logical record.

**Decision:** identify logical records independently of physical primary
keys. During merge, remap colliding physical integer IDs for
independently created records, then rewrite only foreign keys that point
to the remapped logical records. Preserve references to common-base
rows. Validate all constraints.

### 12.7 Discussion: UUIDs for new projects versus compatibility with existing projects

We considered using UUID primary keys for every project. UUIDs generated
independently in each branch practically eliminate ordinary primary-key
collision risk.

However, forcing existing projects to migrate integer primary keys would
undermine the compatibility goal. Many existing databases use `SERIAL`,
`BIGSERIAL`, `IDENTITY` or composite keys.

**Decision:** - New projects: recommend native UUID primary keys; native
UUID can generally act as logical record identity. - Existing integer-PK
projects: keep application primary keys and use an external UUID-based
record identity registry in version-control metadata. - Composite keys:
use internal record UUIDs and store the physical composite key as
structured data. - No-PK tables: explicitly limited support until an
identity strategy is chosen.

The external registry should not require modifying application tables by
default.

### 12.8 Discussion: integer-key remapping

For existing integer-PK tables, the identity registry associates a
logical record UUID with its physical key in a particular commit.

Example: - Branch A creates logical record UUID-A with physical Staff ID
8. - Branch B independently creates logical record UUID-B with physical
Staff ID 8. - When B merges after A, UUID-B is assigned a new target
physical ID, e.g. 9. - Any B-side foreign keys referring to UUID-B are
rewritten to Staff ID 9. - References to pre-existing common-base staff
rows remain unchanged.

The mapping must be based on logical identity and FK metadata. Never
globally replace every value equal to 8. The same integer may appear in
unrelated columns or refer to another record.

Commit-specific physical-key mappings are needed because the same
logical record can have a different physical integer PK after merge than
it had on its original branch.

### 12.9 Discussion: deletion and sequence behavior

A concern was raised about deleting a row and inserting a new row with
the same integer key.

The clarified expectation applies to normal sequence-generated IDs:

``` sql
INSERT INTO staff (name) VALUES ('Staff A'); -- generated ID 4
DELETE FROM staff WHERE id = 4;
INSERT INTO staff (name) VALUES ('Staff B'); -- normally generated ID 5
```

PostgreSQL sequences are not rolled back with transactions, and deleting
a row does not normally cause its sequence value to be reused. Gaps are
expected.

This does not eliminate every identity ambiguity: - A caller can
explicitly insert an old integer ID. - A sequence can be manually
reset. - A row can be deleted/replaced between snapshots. - Explicit
inserts do not automatically advance the sequence.

Therefore sequence values are not logical record identities.
Snapshot-only reconciliation cannot always infer every delete/reinsert
event. Optional triggers, WAL/logical decoding or opt-in hidden UUID
columns may be needed for stronger tracking. In ambiguous cases, the
product must flag the issue instead of guessing.

### 12.10 Discussion: should the product force UUIDs or adapt to existing schemas?

Two product philosophies were considered: - Require users to follow
product-specific conventions such as UUID PKs. - Adapt to existing
PostgreSQL schemas and handle integer PK collisions.

The compatibility-first approach was preferred. Recommend UUIDs for new
projects, but support existing integer-PK projects through identity
tracking and merge-time remapping.

### 12.11 Discussion: branch databases should be isolated

We considered developers working on a shared database while the tool
tracks their changes. The recommended direction is independent
PostgreSQL working databases per branch.

Reasons: - One branch cannot accidentally see or overwrite another
branch's uncommitted changes. - Capturing a branch state is clearer. -
Merge can be validated in a disposable database. - It avoids trying to
infer which developer made which change in one shared mutable database.

Implementation details (database-per-branch, templates, copy-on-write or
managed ephemeral databases) remain open.

### 12.12 Summary of the reasoning chain

1.  We need schema and data versioning, not only migrations.
2.  SQL scripts are useful exports, but insufficient as the canonical
    internal representation.
3.  Diff-only history makes checkout dependent on replaying prior
    commits.
4.  Every commit should therefore have a complete logical state
    representation.
5.  Content-addressed chunks and manifests avoid copying unchanged data.
6.  Branches need isolated working databases.
7.  Relational merges require stable logical row identity, not just PK
    comparison.
8.  UUIDs are ideal for new schemas, but existing integer-PK schemas
    must remain supported.
9.  An external UUID identity registry plus commit-specific PK mappings
    enables integer collision detection and FK remapping.
10. PostgreSQL sequence behavior must be preserved, but sequences are
    not record identities.
11. Snapshot-only identity tracking has unavoidable ambiguity in some
    delete/reinsert cases; expose this and offer stronger tracking modes
    later.

Claude should preserve this reasoning when proposing changes. If a new
implementation idea conflicts with one of these decisions, explain the
trade-off and ask for confirmation rather than silently changing
direction.
