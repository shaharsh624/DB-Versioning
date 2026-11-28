# Phase 1 specification (milestone 1: commit, restore, verify)

STATUS (2026-11-28): REBUILT from this spec on branch `phase-1` (steps A-D). All six milestone 1
acceptance tests pass (tests/integration/test_milestone1_acceptance.py), judged by an oracle independent
of pgv's own code (tests/integration/oracle.py). Full suite: 277 tests; 48 planted bugs all caught
(scripts/mutation_check.py). Awaiting the user's review before the CLI and merge integration; `phase-1`
is not merged into `main` yet. Decisions 1,3,4,6-18 in docs/decisions.md are APPROVED by the user,
including changes 13, 14, 15 (key ranges, raw COPY lines, constraints after load) and the chunk-size
rule (10). Clarifications made while rebuilding are listed at the end of this file.

## Scope of milestone 1
* Schema `public` only (configurable name), single-column INTEGER primary keys only.
* REFUSE (clear error naming every problem, never silently skip): tables with no PK,
  composite or non-integer PKs, views, materialized views, functions/procedures, triggers,
  domains, range/composite types, rules, RLS/policies, partitioning/inheritance,
  unlogged tables, table storage parameters, generated columns, non-default column
  collations, NOT VALID constraints, invalid indexes, FKs to another schema, money and
  other unsupported column types. WARN (not refuse) about comments and GRANTs, which are
  not preserved.
* Why non-integer keys are refused: the approved fallback ("bucket by record UUID") cannot
  locate a row's bucket without already knowing its UUID, i.e. an in-memory key->UUID map.
  Raise this design question with the user before supporting other key types.

## Object store (pgv/storage)
* Protocol `ObjectStore`: put(kind, payload)->(hash, created, stored_bytes), get(hash, kind), exists(hash).
* Local implementation: object = kind + b"\n" + payload; name = SHA-256 of exactly those bytes;
  stored zlib level 1 at objects/ab/cdef...; write to a temp file, flush+fsync, os.replace, fsync
  the directory; clean the temp file on any failure. get() re-hashes and checks the kind, raising
  ObjectNotFoundError / ObjectCorruptError. Kinds: chunk, schema, manifest, commit.

## Chunk format (pgv/core/chunks.py)
`"PGC1" | n:uint32 | n x 16-byte record UUID | n x int64 key (big endian, strictly increasing) |
n raw COPY text lines (one per row, newline terminated)`. Encoder validates ordering, uuid length,
one line per row. Decoder validates magic, truncation, key order, line count.
Bucket = key // width (floor division, so negative keys work). Width is chosen ONCE per table at its
first commit and reused from the parent afterwards (so growth never re-splits):
target bytes = max(16 KB, rows * avg_row_bytes / 8192); rows_per_chunk = target/avg;
width = max(1, rows_per_chunk * (max_key-min_key+1) / rows).

## Manifest and commit objects (pgv/core/manifest.py)
Canonical JSON (sorted keys, no spaces). Manifest: format, schema hash, tables{name:{pk, columns,
width, rows, digest (SHA-256 of all lines in key order), chunks:[[bucket, hash, rows]...]}},
sequences{name:[last_value,is_called]}. Commit: format, parents[], manifest hash, message, author,
UTC time, pg major version. A commit must be restorable from these objects alone.

## Schema description and DDL (pgv/postgres/schema.py, ddl.py)
Capture inside the same REPEATABLE READ transaction as the data, with search_path pinned to the schema.
Use pg_get_constraintdef, pg_get_indexdef, pg_get_expr, format_type. Record enums, ALL sequences
(owned, identity, shared, standalone: type/start/increment/min/max/cache/cycle/owned_by/identity),
tables (columns: type, not_null, default, identity kind + sequence), constraints (p,u,x,c,f) and
non-constraint indexes. Two-phase DDL: pre-data = schema, enums, non-identity sequences, BARE tables
(identity columns created with their sequence options); post-data = sequence OWNED BY, p/u/x keys,
other indexes, CHECKs, then foreign keys last. Round-trip test: capture(rebuild(capture(db))) == capture(db).

## Commit protocol (pgv/core/repository.py, snapshotter.py)
1. One read-only REPEATABLE READ transaction: schema, then each table streamed with
   `COPY (SELECT ... ORDER BY pk) TO STDOUT`, cut at bucket boundaries (memory bounded by ONE
   bucket), then sequences LAST (they show live values, so only ever >= captured keys).
2. Identity: a key present in the parent's chunk for the same bucket keeps its UUID; a new key gets
   uuid4; a missing key is a deletion. Warn (heuristic, not guarantee) when a vanished and an
   appeared row have identical non-key columns: possible PK change. Delete+reinsert of the same
   key is undetectable in snapshot mode (document it).
3. Write chunks, schema, manifest, commit objects; check every referenced object exists.
4. ONE metadata transaction: insert commit + parents and move the branch by compare-and-swap
   (UPDATE ... WHERE commit_id = expected). Mismatch -> BranchMovedError, nothing published.
   Identical manifest -> NothingToCommitError unless allow_empty. Record every attempt in an
   `operations` journal (running/done/failed). Failure at any step leaves only orphan objects.

## Restore (pgv/core/restorer.py)
ONE transaction on an EMPTY target (refuse otherwise): set search_path, pre-data DDL, COPY each table
by feeding chunk.data straight to COPY FROM (no parsing), check chunk count/key range against the
manifest, post-data DDL (re-validates every row), setval every sequence, then VERIFY: per-table row
count + SHA-256 of re-read lines == manifest digest; recaptured schema == stored schema; sequence
states equal. Any failure rolls the whole thing back, leaving the target empty. Reads ONLY the objects
of the requested commit: never opens a parent.

## Metadata database (pgv/core/metadata.py), schema pgv_meta
repositories, commits, commit_parents, refs(kind branch|tag, version, CAS), operations, schema_version
migrations (advisory lock). commits and commit_parents are append-only via triggers. The commit OBJECTS
in the store are the source of truth for history; only branch pointers live solely in the metadata DB.

## Milestone 1 acceptance tests (all against real PostgreSQL)
1 restore equals source (schema, every row, sequences) AND behaves the same afterwards (next serial/identity
  values, unique expression index, FK, CHECK enforcement).
2 unchanged commits share every chunk; a one-row change writes exactly one new chunk; appends touch only
  the tail; surviving rows keep their record UUIDs.
3 every historical commit restores exactly, and a recording store proves only that commit object was read;
  a commit restores from the object store plus a brand-new empty metadata DB.
4 interrupted commits: disk failure on the 2nd chunk write, failure right before publish, two writers
  racing: branch never moves wrongly, retry succeeds, no temp files left.
5 tampering: flipped byte, forged-but-well-formed chunk, missing object: verify reports it, restore
  raises and leaves the target empty.
6 restore refuses non-empty target; unsupported database refused and `init` leaves no repository behind;
  commits record server major version; logs contain no passwords or row data (mask_dsn helper).

## History
The first implementation was lost in a sandbox reset; only this spec survived. The lesson from it
(a test that assumed a number of chunks) is followed in the rebuild: tests assert behaviour, such as
"only touched chunks are rewritten", never a chunk count.

## Where the code is (rebuild)
| Spec part | Code | Tests |
|---|---|---|
| Object store | pgv/storage/object_store.py, local.py | tests/unit/test_object_store.py |
| Chunk format, buckets, width | pgv/core/chunks.py | tests/unit/test_chunks.py, integration/test_chunks_postgres.py |
| Manifest, commit, canonical JSON | pgv/core/manifest.py, canonical.py | tests/unit/test_manifest.py |
| Schema capture, refusals | pgv/postgres/schema.py | integration/test_schema_capture.py, unit/test_schema_model.py |
| Two-phase DDL | pgv/postgres/ddl.py | integration/test_schema_capture.py |
| Snapshotter | pgv/core/snapshotter.py | integration/test_snapshot_restore.py |
| Restorer, offline verify | pgv/core/restorer.py, verify.py | integration/test_snapshot_restore.py |
| Metadata DB | pgv/core/metadata.py | integration/test_repository.py |
| Commit protocol | pgv/core/repository.py | integration/test_repository.py |
| Acceptance 1-6 | (all of the above) | integration/test_milestone1_acceptance.py |

## After milestone 1
CLI (Typer: init, status, commit, log, restore, verify), then diff, branches + isolated working
databases, then merge. Merge code from Phase 0 (pgv/identity, pgv/merge) works on in-memory Snapshots;
it must be adapted to read chunks. Still unsolved: schema changes between commits and schema merge,
composite/non-integer keys, unique-key clashes as readable conflicts, crash recovery/GC, cross-version
restore.

## Clarifications made while rebuilding (step A)
* Empty table: its key-range width is `null` in the manifest until the first commit in which it
  has rows; the width is chosen then and kept forever. (Choosing it from zero rows would freeze
  a meaningless width.)
* `put()` of an object that already exists re-reads and re-hashes the stored copy; a damaged copy
  is rewritten instead of silently reused by the new commit. Cost: one read of each unchanged
  chunk per commit (SHA-256 runs at ~1.8 GB/s, E2).
* Windows cannot fsync a folder, so the last rename before a power cut can be lost there. That
  loses an object, never publishes a broken one: the commit protocol checks every referenced
  object exists before publishing, and verify/restore detect a missing one.
* Git branches: `main`, one branch per phase (`phase-1`), feature branches `phase-1-<feature>`.
* Known limit of fixed widths (not a change, a caveat): the width is fixed at first commit, so a
  table that later grows ~1000x makes ~1000x more chunks (manifest grows by one entry per chunk),
  and keys that later fill a sparse range make chunks bigger. A rare, explicit "re-chunk" (rewrites
  that table once) can be added in Phase 4 if measurements show it is needed.

## Clarifications made while rebuilding (step C)
* Chunk size limit: one key range may hold at most 64 MB (configurable, `max_chunk_bytes`);
  beyond that the commit fails with ChunkTooLargeError instead of letting memory grow.
* First commit of a table runs one extra scan (`count`, `min`, `max`, approximate text size) to
  choose its key-range width. Later commits reuse the width and do not need it.
* Schema changes between commits are ALLOWED for commit/restore: every commit stores its complete
  schema, and identity follows the primary-key value (a table keeps its record UUIDs if its key
  column keeps its name; a renamed table or key column starts with new identities). Diffing and
  merging schema changes remain unsolved (Phase 2/3).
* Operations journal stores only ids, counts and the error CLASS (plus SQLSTATE), never error
  messages: PostgreSQL messages can quote row values ("Key (email)=(...) already exists").
* Restore verifies after loading by re-reading every table, re-capturing the schema and comparing
  sequence states, all inside the same transaction; any mismatch rolls everything back. A commit
  from another PostgreSQL major version is attempted with a warning: this verification is the guard.
* `TRUNCATE pgv_meta.commits` is blocked twice: by its own trigger and because the foreign key
  forces it to cascade into commit_parents, whose trigger also refuses.
