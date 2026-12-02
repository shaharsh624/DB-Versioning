# Phase 4c, 4d, 4e specification (breadth, identity tracking, remote repositories)

STATUS (2026-11-29): **APPROVED by the user** (decisions 44-52). 4c keys being built on branch `phase-4c`.
New decisions 44-52 are listed in section 4 and in docs/decisions.md as "Proposed".

Context: Phase 4 was split into sub-phases (decision 37). 4a (reliability) is built and merged;
4b (measurement) is done, its report kept on the local branch `phase-4b-bench`, optimisations deferred.
This document designs the rest. Each part still gets its own acceptance tests and approval gate.

## 1. 4c Breadth: what pgv can version

### 1.1 Keys that are not a single integer (decisions 44-47)

Today only tables with a single smallint/integer/bigint primary key are accepted. Two cases matter in
real projects:

**(a) Native UUID primary keys** (common in new projects, recommended by context 2.6).
* **Record identity = the key itself.** No separate UUID is invented; the key IS the identity, so two
  branches can never mistake one record for another.
* **Chunking by key ranges, exactly like integers** (decision 44 as amended 2026-11-29): the UUID is
  read as the 128-bit number it is, and the range width is fixed at the first commit from the real
  smallest and largest key. Random UUIDs (version 4) spread evenly; time-ordered UUIDs (version 7,
  whose first bits are a timestamp) put new rows in new ranges at the end, so appends touch few chunks.
  *Why amended:* the first design bucketed by the UUID's first 32 bits with a fixed bucket count; for
  v7 UUIDs those bits are a timestamp, so every row created within several YEARS fell into one bucket
  and grew until the 64 MB chunk limit stopped the commit. A test caught it before anything relied on it.
  Honest cost: with random v4 keys, inserting rows scatters them over many chunks (E2 measured this
  pattern: many chunks rewritten per commit). That is inherent to random keys, not fixable by pgv.

**(b) Everything else: text, other types, composite keys.**
* A separate record UUID per row, carried from the parent exactly as for integers.
* **Hash buckets:** bucket = the first bits of the MD5 of the key's canonical text (its COPY text),
  with a fixed bucket count chosen at the first commit. MD5 is used only to spread keys evenly, not for
  security, and gives the same answer on every PostgreSQL version and platform.
* **Streaming still holds one bucket at a time:** PostgreSQL computes the bucket itself
  (`ORDER BY bucket, key`), so rows arrive grouped by bucket. Python computes the same value from the
  key for lookups (merge, identity carry-over).
* **Sorting inside a chunk is by the key's bytes**, never by the database's collation, which can
  differ between servers (the same reason E1 sorts by encoded bytes).
* **Chunk format PGC2:** like PGC1, but with a variable-length key block. PGC1 chunks stay readable,
  and integer-key tables keep producing PGC1.

**Merge with such keys (decision 46).** Only integer keys with a sequence can be renumbered. For
UUID keys, the same key on both branches IS the same record: compared normally, with an add/add
conflict if it differs. For other keys, the same key inserted independently on both branches is a
conflict ("the same key was created on both branches"), which `--prefer` can settle. pgv cannot invent
a new natural key.

*As built (step K5), within decision 46:*
* The same natural key created on both branches with **identical** content is agreement, not a
  conflict: the merge keeps ours' record (and its identity).
* Foreign keys may have several columns (they must reference the target's full primary key, in key
  order). A composite key may itself contain a foreign key, e.g. `(staff_id, day)`; if the merge
  renumbers that staff record, the key follows the new number, and so does every row pointing at it.
* A foreign-key column may be part of the key only for non-integer keys (an integer key that is also a
  foreign key could be renumbered twice); that case stays refused, as in Phase 3.
* When the merge decides that a key belongs to a different record than ours' (`--prefer theirs` on a
  collision), the capture of the merge result now follows the merge's decision instead of reusing ours'
  identity for that key. The merger's identity check after capture enforces this for every merged row.
* Anything the plan cannot see (for example a key that moves onto another key that also moves) is
  still caught by the scratch database's duplicate-key check before anything is published.

**Tables without any primary key stay refused (decision 47).** A later option: an explicit key taken
from a UNIQUE constraint over NOT NULL columns, chosen by you per table. Not part of this phase.

### 1.2 More column types (decision 48)
Each type is added only after an exact round-trip test, like E1's, and a merge test:
* network: `inet`, `cidr`, `macaddr`, `macaddr8`;
* bit strings: `bit(n)`, `varbit`;
* `xml` (stored and compared as text);
* ranges and multiranges of supported types (`int4range`, `tstzrange`, `datemultirange`...);
* `money`: its printed form depends on the session's currency locale (`lc_monetary`), so the pinned
  session settings gain `lc_monetary = C`, the same reason as DateStyle;
* domains over supported types (a domain is a schema object: captured with its CHECKs, created first);
* arrays of all of these.
Still refused: composite types, extension types (hstore, PostGIS), large objects.

*As built (4c types):*
* Probed first on the real server: every type above round-trips exactly through COPY text.
* **Bug found and fixed (also affected 4c keys):** hash-key text was computed in SQL with a
  `::text` cast, which is NOT what COPY prints for every type: it drops `char(n)`'s padding and
  adds inet's `/32`. Such keys made PostgreSQL and pgv disagree on buckets (the capture refused,
  so nothing was ever filed wrongly). The key text now comes from the type's output function,
  `format('%s', v)`, exactly what COPY uses.
* **Ranges: built-in only** (`int4range`, `int8range`, `numrange`, `daterange`, `tsrange`,
  `tstzrange` and their multiranges). A user-defined range type (`CREATE TYPE ... AS RANGE`) is a
  schema object with its own subtype functions, and stays refused for now.
* **money:** `lc_monetary = C` is pinned. The test server only has the C and en_US locales, so
  the test proves the pin (a database default of en_US is overridden; drift is detected), not a
  different currency format.
* **Domains: created complete, before loading** (not two-phase like table constraints).
  PostgreSQL refuses `ALTER DOMAIN ... ADD CONSTRAINT / SET NOT NULL` once any column holds an
  array of the domain, so the rules cannot be added after loading. COPY therefore checks each
  value as it arrives. In a merge, each table is loaded under a savepoint, so a domain rule
  broken by the combination of both sides is a readable "constraint" conflict.
* A domain's base type must itself be versionable (a supported built-in type, an enum or domain
  of the schema, or an array of those); a non-default collation or a NOT VALID domain rule is
  refused; GRANTs on a domain are warned about, not preserved.
* Domains are ordered so a domain comes after the domain it is based on. Schemas without
  domains encode to exactly the same bytes as before.
* Domain-typed primary keys are "hash" keys, never renumbered.
* **Bug found and fixed:** rebuilding a working database after a schema change (update, and the
  end of a merge) did not drop domains, so the recreate failed with "type already exists".

### 1.3 More schema objects (decision 49)
* **Views:** definition via `pg_get_viewdef`. Created after the tables, ordered by their
  dependencies on each other.
* **Materialized views:** the definition is versioned; their DATA is not (it is recomputed). After a
  restore, pgv runs `REFRESH MATERIALIZED VIEW`, and says so.
* **Functions and procedures** in SQL or PL/pgSQL: definition via `pg_get_functiondef`. Created
  BEFORE the tables, because defaults and CHECKs can call them. Other languages are still refused.
* **Triggers:** definition via `pg_get_triggerdef`. Created LAST, after the data is loaded, so they do
  not fire on restored rows.
* **Row-level security policies**, and **comments** (now versioned instead of only warned about).
* Merge: each object as a whole (definition text, three-way per object, like tables in Phase 3).
* Still not versioned: extensions, roles, GRANTs (they depend on roles that may not exist where you
  restore). Event triggers and foreign tables remain refused.

*As built (4c objects), within decision 49:*
* **One generic model** (`pgv/postgres/objects.py`): every object is (kind, name, phase, create SQL,
  drop SQL, dependencies). Diff, merge and working-database resets need no code per kind.
* **Phases:** functions before domains and tables, with `check_function_bodies = off` like pg_dump
  (a body may name a table created later); functions taking a domain go after the domains; views,
  materialized views (created empty) and SQL-standard `BEGIN ATOMIC` functions after the tables,
  because PostgreSQL parses their bodies at creation; after the data: matview refresh, matview
  indexes, row-level security, policies, triggers, comments.
* **The order is recomputed from the dependencies** whenever SQL is generated, because a merged
  schema mixes both sides' objects.
* **A `BEGIN ATOMIC` function used by a table default, CHECK, index or domain is refused:** it would
  need to exist before the table and after it at once. Writing it with a quoted body (`AS $$ ... $$`)
  works.
* **`row_security = off` is pinned:** if a policy applies to pgv's role (FORCE ROW LEVEL SECURITY),
  PostgreSQL raises an error instead of silently hiding rows, and the commit is refused with a clear
  message. Without this, a commit could quietly miss rows.
* **Reload of a working database:** triggers, policies and RLS are taken off before TRUNCATE + COPY and
  put back after (comments too, since dropping a trigger drops its comment), and matviews are
  refreshed. Triggers never fire on reloaded or restored rows.
* **Merge:** each object is merged whole; an object whose dependency the other side removed is a
  conflict ("depends on function shout(), which the merge removes").
* **Comments** on the `public` schema itself are not versioned (every PostgreSQL has one built in, so
  every repository would suddenly change). Triggers' and policies' comments are included through
  their table.
* **Honest limit:** dependencies inside a quoted function body are invisible to PostgreSQL, so a body
  that uses another schema, or a dropped table, is not detected before it runs.
* Policies naming roles are warned about: the roles must exist where the commit is restored.

## 2. 4d Exact identity tracking, opt-in (decision 50)

Snapshot comparison cannot see two things (context section 4): a row deleted and re-inserted with
the same key between commits (it looks like an edit), and a primary-key change (it looks like delete +
insert, today only warned about). 4d makes both exact, for repositories that ask for it:
* `pgv track enable` installs a schema `pgv_track` in the working database: one change table, plus a
  small AFTER trigger on each versioned table. Each trigger writes (table, old key, new key, kind of
  change) for every insert, update and delete, and for TRUNCATE.
* The capture reads that change table **in the same snapshot** as the data:
  * a key change keeps the record's identity;
  * a delete plus re-insert gets a new identity.

  After a published commit the change table is cleared.
* **This modifies your database,** so it is strictly opt-in. Its cost is one extra row write per
  changed row. `pgv track disable` removes everything again. The `pgv_track` schema and its triggers
  are never versioned themselves; capture recognises them by name and schema.
* Working databases created by `checkout` get the tracker automatically when the repository uses it.
* *As built (4d):*
  * **What is logged:** only what can change identity: INSERT, DELETE, an UPDATE that changes the
    primary key, TRUNCATE. Updates that keep the key cost nothing. The trigger computes the key text
    with exactly the SQL that files rows into chunks, inside a function that pins pgv's session settings,
    so a user session with another DateStyle or TimeZone writes the same key.
  * **Replay, then check:** per table, the log is replayed (insert = new record, delete = gone, key
    change = the record moves, truncate = all gone) and then checked against the rows actually read. Any
    disagreement (a trigger was disabled, the log was edited) or ambiguity (a DEFERRABLE key letting two
    rows share a key mid-statement) makes that table fall back to comparison, with a warning. Never a guess.
  * **The log is relative to a base commit** (`pgv_track.state`). After publishing, exactly the rows that
    were read are deleted (changes committed after the capture's snapshot stay for the next commit) and the
    base moves. If that clean-up fails, the next commit sees the mismatch and compares instead of
    replaying stale entries.
  * **pgv's own writes are never logged:** resets (update, merge) suspend the trigger for their transaction
    and then restart the log at the new commit; not a single log row is written for reloaded rows.
  * **`pgv track enable`** installs the tracker in every working database (each must be committed first:
    changes made before tracking started cannot be tracked), all or nothing, and marks the repository
    (metadata migration v3) so `checkout` installs it in new working databases. `pgv track disable` removes
    every trace; `pgv track status` shows the logged changes per branch.
  * **Merge follows key changes:** an integer key was never part of the compared row (it can be
    renumbered), so before tracking a record's integer key could not change. Now the key itself is merged
    three ways: theirs changed it, ours did not -> theirs' key (renumbered only if that number is taken,
    as in decision 12); both changed it differently -> conflict. Text and composite keys were already
    compared as columns.
  * **Statistics:** a moved record counts as updated (not deleted + inserted); a delete + re-insert counts
    as one deletion and one insertion.
  * **Cost and limits, honestly:** one extra row write per insert, delete or key change, plus a small
    trigger call per changed row; the log is read into memory at commit (proportional to the changes, not
    the table). Changes made with triggers switched off (`session_replication_role = replica`, a disabled
    trigger) are not tracked: they are compared, as without tracking. uuid keys need no tracking (the key IS
    the identity). Installing triggers needs the right to create triggers on the tables (their owner).
* Not chosen: logical decoding (WAL). It needs `wal_level = logical`, which means a server restart and
  server configuration, plus a replication slot that fills the disk if pgv stops reading it.

## 3. 4e Remote repositories (decision 51)

Share a repository between machines, like `git push` / `git fetch` / `git clone`:
* **A remote is an object store** (another folder, e.g. a network share, or an S3-compatible bucket)
  **plus a metadata database** (PostgreSQL, as now). `pgv remote add origin ...` records it, with
  credentials never stored (environment or the provider's own config files only).
* **push BRANCH:** upload every object reachable from the branch that the remote lacks. Only then
  compare-and-swap the remote branch, the same "publish last" rule as a local commit. An interrupted
  push leaves only orphan objects on the remote (its GC removes them), never a branch pointing at
  missing data.
* **fetch:** download commit objects and the remote's branches as read-only "remote-tracking" names
  (`origin/main`), then merge them with the Phase 3 merge.
* **clone:** fetch plus checkout. **Partial clone:** fetch commits and manifests only; chunks are
  downloaded when a restore or checkout first needs them (a local store with the remote behind it).
* Objects are content-addressed, so a retry after a network failure just continues: an object that
  arrived is identical whoever sent it.
* S3 support needs a new dependency (`boto3`), installed only with an extra (`pip install pgv[s3]`).
  Tests run against a real S3-compatible server, not a mock (planned: MinIO in Docker; since 2026-12-02:
  SeaweedFS, see below).
* *As built (4e):*
  * **Every object is copied with get() then put():** checked by its hash at the source and hashed again at
    the destination, so a damaged object is never passed on (a damaged remote manifest makes clone fail,
    tested).
  * **Push:** objects, then commit rows in the remote metadata (parents first), then LAST a compare-and-swap of
    the remote branch, and only as a fast-forward ("fetch and merge first" otherwise). An interrupted push
    leaves the remote branch untouched; the retry writes nothing new and just moves it.
  * **Fetch** records commits locally and replaces the remote-tracking names `origin/<branch>` (metadata
    migration v4); `merge origin/main`, `checkout -b x origin/x` and garbage collection (they are roots)
    understand them.
  * **Clone** = new local repository + fetch + local `main` at `origin/main` + checkout. **Partial clone**
    (`--partial`) copies commits, manifests and schemas only; the folder's config records `lazy_remote`, and a
    lazy store downloads each chunk the first time anything reads it, then keeps it (tested: checkout downloads
    exactly the head's chunks; restoring an older commit then downloads only the chunks it adds).
  * **Credentials:** a remote's metadata connection string is refused if it contains a password; S3 endpoint and
    keys come only from the environment / AWS configuration files.
  * **S3 (`pip install pgv[s3]`, boto3):** same object format as folders, under `prefix/objects/ab/...`; an S3 PUT
    is atomic and durable on return. The remote tests are parametrized over a folder and S3; the S3 run needs
    `PGV_TEST_S3=s3://bucket` plus `AWS_ENDPOINT_URL` and keys. The MinIO image could not be pulled
    (2026-11-29) and the user accepted 4e without the S3 run.
  * **S3 run, 2026-12-02 (decision 51 amended):** MinIO's free edition was archived in April 2026, so the
    tests use **SeaweedFS 4.56** (Apache 2.0, a Windows build, no account): `. .\scripts\setup_test_s3.ps1`
    downloads it (MD5 checked), starts it on 127.0.0.1:8333 with a test-only key and sets the variables for
    that terminal. All S3 tests pass. The run found gaps in the tests, not the code: reading the wrong kind
    of object, two remotes in one bucket (prefixes), listing, repair of a damaged object and raw (encrypted)
    objects were not checked on S3. Added: a store contract test and an encrypted push/clone test, both run
    on a folder and on S3, and 7 planted S3 bugs (`mutation_check.py`, run only when `PGV_TEST_S3` is set).
    **Limit:** SeaweedFS is S3-compatible, not Amazon S3; Amazon S3 itself has not been tried.
* Not in this phase: client-side encryption of objects (plan section 12). It is worth adding before
  pushing data to a shared or cloud store, and the report will say so.

## 4. Decisions to approve

| # | Decision | Recommendation |
|---|----------|----------------|
| 44 | Native UUID keys: the key is the record identity; buckets by the UUID's leading bits, fixed count | Yes |
| 45 | Other and composite keys: record UUIDs as for integers; buckets by MD5 of the key's COPY text (computed by PostgreSQL for streaming, by Python for lookups); in-chunk order by key bytes; chunk format PGC2 | Yes |
| 46 | Merge: only integer keys with a sequence are renumbered; UUID keys are compared as the same record; other keys created on both branches are a conflict (`--prefer` resolves) | Yes |
| 47 | Tables without a primary key stay refused | Yes |
| 48 | New types: network, bit strings, xml, ranges/multiranges, money (lc_monetary pinned), domains, arrays of these; each after an exact round-trip test | Yes |
| 49 | New schema objects: views, materialized views (data recomputed), SQL/PL/pgSQL functions and procedures, triggers (created after loading), RLS policies, comments; merged as whole objects | Yes |
| 50 | 4d: opt-in trigger-based tracking in a `pgv_track` schema, read in the capture snapshot; logical decoding not used | Yes |
| 51 | 4e: remotes = object store (folder or S3) + metadata DB; push publishes last; fetch with remote-tracking names; clone and partial clone; S3 as an optional extra; MinIO for tests | Yes |
| 52 | Order: 4c keys, then types, then schema objects, then 4d, then 4e; each part has its own acceptance tests and approval gate | Yes |

## 5. Acceptance tests (outline; detailed per part when it starts)
* **4c keys:**
  * UUID-key and text-key tables commit, restore, diff and merge exactly, checked by the SQL oracle;
  * appends with UUID v7 keys touch only the last chunks;
  * text keys created on both branches are a conflict;
  * old PGC1 repositories still restore.
* **4c types:** every new type round-trips value for value; `money` gives the same result under
  different session locales.
* **4c objects:**
  * a database with views, a matview, functions, triggers and policies restores and behaves the same
    (probes, as in milestone 1);
  * triggers did not fire during restore;
  * a disjoint view change and a function change merge; conflicting definitions are refused.
* **4d:**
  * delete plus re-insert of the same key gets a new identity;
  * a key change keeps the identity, and the merge then follows it;
  * disable removes every trace.
* **4e:**
  * push and clone between two repositories reproduce every commit exactly;
  * a push interrupted midway never moves the remote branch;
  * a partial clone restores while downloading only the needed chunks;
  * the same tests run against a local folder and against a real S3-compatible server (SeaweedFS).
