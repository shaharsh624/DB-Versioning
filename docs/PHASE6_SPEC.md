# Phase 6: extensions and partitioned tables (6a, 6b, 6c built 2026-12-04: decisions 71, 72; 6d: Pagila blocked by T10)

Why: the Pagila trial (docs/TRIAL_PAGILA.md) showed that a realistic PostgreSQL 18 database is refused at
`pgv init` for two remaining reasons: an **extension** (pgvector, finding T4) and a **partitioned table**
(`payment`, finding T5). Both are common in real systems. plan.md lists "support every extension" as an
initial non-goal and "restore fidelity for extensions" as an open question, so this phase widens the plan
on purpose and needs your approval. Nothing here is built until you approve it. Decision numbers continue
from 71.

## 6a. Small items first (T8, T9)

* **Grouped refusals (T8).** Today Pagila's refusal is 418 lines for ~4 reasons. Group repeats: one line per
  reason with a count and the first few names ("55 tables: partitioning is not supported: payment_p2022_01,
  ... (52 more)"); `--json` still lists every item.
* **Both PostgreSQL versions in one command (T9).** `scripts/test_matrix.ps1` runs the suite and the planted
  bugs on the 16 container and on the 18 container, one after the other, and prints one summary.

## 6b. Extensions (T4)

How PostgreSQL works: `CREATE EXTENSION vector` runs a script shipped with the server that creates many
objects (types, functions, operators, index methods). PostgreSQL remembers which objects belong to the
extension. The extension's files must be installed on the server; pgv cannot ship them.

Proposal:
1. **An extension is one schema item:** name, version, and the schema it is installed in. Its member objects
   (the 241 pgvector functions, types, operators...) are NOT captured: they come back with the extension.
   Diff shows `+ extension vector 0.8.7`; merge treats it like any other object (both sides add the same
   extension: fine; different versions: conflict).
2. **Restore:** before creating anything, pgv checks that the target server has every extension available
   (and at a version it accepts, see question E3), and refuses with a clear list if not. Who creates it:
   see question E1. (pgvector is NOT a "trusted" extension: only a superuser can install it. Most common
   extensions, e.g. citext, hstore, pgcrypto, pg_trgm, ltree, cube, uuid-ossp, are trusted: the database
   owner can install them.)
3. **Columns of an extension's type** (`vector(20)`): pgv saves values as the text PostgreSQL prints, and
   only accepts a type after proving that text round-trips exactly. Which extension types: question E2.
4. **Indexes using an extension's method** (`USING hnsw (embedding vector_cosine_ops)`): kept as their
   definition text, like every other index; they work once the extension exists.
5. **Where the extension lives:** often a separate schema (`CREATE EXTENSION ... SCHEMA extensions`), which
   today counts as an unsupported dependency outside the versioned schema. Question E4.
6. **Still refused:** extensions that keep their own data in tables ("configuration tables", e.g. PostGIS's
   `spatial_ref_sys`), and objects of the user's that an extension later "adopted" (`ALTER EXTENSION ADD`).

## 6c. Partitioned tables (T5)

How PostgreSQL works: `payment` is a *partitioned table* (it holds no rows itself) with 55 *partitions*
(real tables), each holding one month. A row inserted into `payment` is routed to the right month. The
partitions can themselves be partitioned. A primary key must include the partitioning column, so Pagila's is
`(payment_date, payment_id)`.

Proposal (question P1): **version a partitioned table as ONE logical table.**
* Data: read and saved through the parent, as one table; restore creates the parent and every partition
  with its bounds, then loads through the parent (PostgreSQL routes each row). ~~A row whose date changes moves
  partitions: for pgv that is an ordinary update, not a delete plus an insert.~~ **Corrected 2026-12-04 while
  building:** this was wrong. PostgreSQL requires the partition column in the primary key, so a row that moves
  partitions always changes its key: snapshot comparison sees a delete plus an insert (as for any key change),
  and tracking cannot follow it either, because PostgreSQL runs the move as a DELETE and an INSERT and fires no
  UPDATE trigger. A merge then reports it as a conflict (tested); it never guesses.
* Schema: the partitioning rule (`RANGE (payment_date)`), and each partition with its bounds
  (`FOR VALUES FROM ... TO ...`, `DEFAULT`, `IN (...)`, `MODULUS/REMAINDER`) and its own sub-partitioning.
  Adding or removing a partition is a schema change; diff and merge handle partitions by name (two
  branches adding different months combine; overlapping bounds are refused by PostgreSQL in the merge's
  scratch database and reported as a conflict).
* Things PostgreSQL copies onto every partition automatically (the parent's indexes, keys, triggers,
  foreign keys) are recognised and not captured twice.
* **Per-partition objects** (question P2). Pagila defines its three foreign keys on each partition
  separately (55 x 3), not on the parent. When the same foreign key exists on every partition, pgv can
  treat it as the table's foreign key (merge needs that to renumber ids by identity). An index or
  constraint on only some partitions is a different case.
* Keys: the primary key includes the partition column, so rows are identified by the whole key (a "hash"
  key, decision 45). Honest limit, unchanged by this phase: rows added on two branches get `payment_id`
  values from the same sequence; they do not collide (their dates differ) but the same `payment_id` can
  then appear twice in the merged table, because PostgreSQL itself only enforces `(payment_date,
  payment_id)` as unique.
* Still refused: old-style inheritance (`INHERITS`), a partition that is a foreign table, partitions in
  another schema.

## 6d. Finish the Pagila trial

**Status 2026-12-04:** with 6a-6c built, `pgv init` on Pagila reports 3 problems (was 1,348), all one new
finding, T10 (docs/TRIAL_PAGILA.md): Pagila defines its three foreign keys on only 6 of its partitions
(2022_01 to 2022_06), which rule P2 refuses. The user decides how to go on.

Planned: with 6a-6c built, `pgv init` must accept Pagila unchanged. Then the team trial continues as planned:
branches, merges with id collisions, conflicts, push/clone, the web UI, timing and storage numbers.

## Order and size

6a (small) -> 6b (large) -> 6c (large) -> 6d. Each on its own feature branch off `phase-6`, with tests on
PostgreSQL 16 and 18, planted bugs, and a gate for your approval.

## Open questions

All answered by the user on 2026-12-03 (each time the recommended option). They become decisions 71+ when
each part is built.

| # | Question | Answer |
|---|---|---|
| E1 | Who creates an extension on restore? | **pgv tries, else refuses.** pgv runs `CREATE EXTENSION` itself (works for trusted extensions and for a superuser); if the server says no, pgv refuses before creating anything and says who must install it (e.g. "ask a superuser to run CREATE EXTENSION vector"). An extension already present at the right version is used as is. |
| E2 | Which extension types can be column types? | **Tested allowlist.** Only extension types pgv has tests proving an exact text round trip (to start: pgvector `vector`, `halfvec`, `sparsevec`; citext; hstore; ltree; cube); any other extension type is refused by name. The list grows type by type, each with tests. |
| E3 | Source and target extension versions differ? | **Same version, else refuse.** Restore needs the exact version recorded in the commit to be available on the target; otherwise refuse with both versions named. (No automatic `ALTER EXTENSION UPDATE`.) |
| E4 | Extensions installed in another schema? | **Yes, as a requirement.** An extension living in another schema (e.g. `extensions`) is recorded with that schema; restore creates the schema if missing and the extension in it. Only the extension's own objects may live there; anything else in that schema is still an unsupported outside dependency. |
| P1 | A partitioned table: one logical table or one table per partition? | **One logical table** (data and keys through the parent; partitions and bounds are schema). |
| P2 | Objects defined on individual partitions? | **Capture them.** Each partition's own indexes and constraints are saved and recreated. A foreign key present on EVERY partition is treated by merge as the table's foreign key (ids remapped by identity); a foreign key on only SOME partitions is refused, because merge could not remap it safely. |
| P3 | Which partitioning features in this phase? | **All declarative kinds:** RANGE, LIST, HASH, DEFAULT partitions, sub-partitioned partitions. Still refused: `INHERITS`, foreign-table partitions, partitions in another schema. |
| O1 | Order of the parts | **6a, 6b, 6c, 6d.** |
