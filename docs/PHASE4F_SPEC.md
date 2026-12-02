# Phase 4f: closing Phase 4's loose ends (APPROVED 2026-11-30, decision 55 amended)

Phase 4 (reliability and scale) is built and on `main`. These are the items it left open, with a
proposal for each. Nothing here is built until you approve it. Decision numbers continue from 52.

## 0. What stays as it is

* **S3 test run:** blocked on a reachable S3-compatible server (the MinIO image could not be pulled).
  No code is needed; the tests run as soon as `PGV_TEST_S3` and the endpoint are set. Not part of this plan.
  *Done 2026-12-02 with SeaweedFS (MinIO was archived): see PHASE4CDE_SPEC.md, decision 51.*
* **Retention of old history** (plan section 12, "retention and deletion policies"): really deleting old
  data from history means rewriting commits, which changes every later commit id and breaks every clone.
  That is a large, separate design (like `git filter-repo`). **Proposed: defer** (decision 57). Today,
  `pgv gc` already deletes everything no branch can reach.
* **Still refused, on purpose:** GRANTs and roles (they belong to the server, not the database), extension
  types (PostGIS, hstore: they need the extension installed where you restore), rules (deprecated in practice),
  functions in languages other than SQL and PL/pgSQL.

## 1. F1: make the "cancel from another session" test deterministic (test only)

The 4a test cancels the capture when its first chunk is cut. If PostgreSQL has already sent the whole table
into the client's buffer by then, there is nothing left to cancel, so the test sometimes fails under load.
**Fix:** another session holds a lock on a table, so the capture's query is visibly *waiting* in PostgreSQL
(`pg_stat_activity.wait_event_type = 'Lock'`); the test cancels it then. Same behaviour proven, no timing luck.

## 2. F2: speed-ups from the 4b benchmarks (decision 53)

From `docs/PHASE4B_RESULTS.md` (branch `phase-4b-bench`), the three small-to-medium ones:

| | Change | Effect |
|---|---|---|
| A | Each chunk reference in the manifest also stores a fingerprint of the chunk's *rows* (manifest format 3). When a key range's rows have the same fingerprint as the parent's, the parent chunk is reused **without opening it**. | `commit`/`status` of a mostly unchanged database read only the changed ranges; on Windows this also removes the antivirus first-read cost (about 6 ms per file). Old manifests keep working: they just take today's path once. |
| B | `doctor` verifies each object once, not once per commit that uses it | doctor on a long history: from per-commit cost to one full pass |
| C | The in-place reload (update, fast-forward, end of merge) drops indexes and keys around the load and re-creates them, like restore | about 2x faster last step |

Not proposed now: pack files (D) and a merge without the scratch reload (E); both are large and only worth
it if A to C are not enough. Excluding the object folder from Windows Defender stays your decision, not code.

## 3. F3: encryption of objects on remotes (decision 54)

Needed before pushing real data to a shared folder or a cloud bucket.

* **Where:** objects are encrypted when they are **pushed** and decrypted when **fetched** (and by a partial
  clone's lazy store). The local object store stays as today: protecting your own disk is the operating
  system's job (BitLocker, FileVault, LUKS). This keeps every local command exactly as fast as now.
* **How:** AES-256-GCM (authenticated: a modified object is detected, not decrypted into garbage), a random
  nonce per object. This needs the `cryptography` package (a download of a few MB, as an optional extra
  `pgv[encryption]`; **I will ask before installing it**). Python's standard library has no AES.
* **Names leak nothing useful:** today an object's name is the SHA-256 of its content, so someone holding the
  remote could *confirm a guess* ("is the row 'salary=90000' in there?") by hashing it. On an encrypted remote
  the name is instead an HMAC of the content hash under a key derived from your key, so names are meaningless
  without it. Deduplication still works (same content, same key, same name).
* **The key is never stored by pgv:** it comes from `PGV_ENCRYPTION_KEY_FILE` (a file you keep elsewhere) or
  `PGV_ENCRYPTION_KEY`. The remote's metadata records only that it is encrypted plus a *key check value*, so a
  wrong or missing key is refused with a clear message instead of failing on the first object.
* **Honest limits:** losing the key means the remote's data is gone for good. Object *sizes* and *counts* stay
  visible (roughly how big each table is and how much changed). Branch names, commit messages and authors in the
  remote metadata database are not encrypted (protect that database's access instead).

## 4. F4: tables without a primary key (decision 55, the option decision 47 left open)

Today a table without a primary key is refused. Proposal: if it has a **UNIQUE constraint over NOT NULL
columns**, you can choose it as the table's versioning key (`pgv key set TABLE CONSTRAINT`). The choice is
recorded in the schema object (so every commit knows how its rows were keyed) and the table is then handled
exactly like a text/composite-key table from 4c (hash buckets, record UUIDs, merge by key). A table with no
such constraint stays refused: pgv cannot tell its rows apart, and will not guess.

**Amendment (your decision, 2026-11-30):** if the chosen constraint is later **removed or changed**, pgv must
**warn** you, on every commit and in `status`. Because pgv never guesses identity, it then keeps keying the
table by the recorded columns only while the data is still unique and NOT NULL on them (checked at every
commit); as soon as two rows share a key (or a key column holds NULL), the commit is refused with a clear
message naming the table, until you restore the constraint or choose another one.

## 5. F5: more schema objects through the 4c framework (decision 56)

Each one only after a round-trip and a merge test, like 4c:
* **composite types** (`CREATE TYPE pair AS (a int, b int)`) and columns of them;
* **user-defined range types** (`CREATE TYPE r AS RANGE (subtype = ...)`);
* **aggregates** written with SQL or PL/pgSQL functions.

## 6. F6: excluding and masking data (decision 58) — your call

Plan section 12 asks for "excluding or masking selected columns/tables where appropriate". Proposal:
* **exclude a table's data:** the table's schema is versioned, its rows are not (restore leaves it empty);
* **mask a column:** its values are replaced at capture by a fixed SQL expression you give (e.g. `NULL`,
  `'***'`, `md5(email)`); restore gets the masked values.
* Recorded in the schema object, so a restore says clearly which data is not real.
* **Refused** when masking would break the database: a masked column that is part of a key, a UNIQUE
  constraint or a foreign key, or a NOT NULL column masked to NULL.
* **Honest limit:** masked or excluded data cannot be restored from pgv, ever. That is the point, but it means
  a restore is no longer a full copy.

This is useful but changes what a commit *means*, so I recommend it only if you need it now.

## 7. Decisions to approve

| # | Decision | Recommendation |
|---|----------|----------------|
| 53 | Speed-ups A (row fingerprints in manifest format 3, reuse without opening), B (doctor verifies once), C (reload drops/re-creates indexes) | Yes |
| 54 | Remote objects encrypted with AES-256-GCM at push, HMAC names, key only from a file/env, key check value; local store unencrypted; `cryptography` as optional extra | Yes |
| 55 | A table without a primary key can be versioned by a chosen UNIQUE NOT NULL constraint, recorded in the schema object | Yes |
| 56 | Composite types, user-defined range types, SQL/PL/pgSQL aggregates as versioned objects | Yes |
| 57 | Retention by rewriting history is deferred | Yes |
| 58 | Table exclusion and column masking, recorded in the schema object, refused where it would break keys | Only if needed now |

**Order:** F1, F2, F3, F4, F5 (then F6 if approved). Each part ends with its own tests, planted bugs and a
review gate, as before.

## As built

**F1.** The cancel test now waits until PostgreSQL itself reports the capture as waiting on a lock held by
another session, then cancels it. (It waits while reading the schema: some of PostgreSQL's definition
functions open the table.) Five runs out of five pass, nothing depends on timing.

**F2 (decision 53).**
* A: manifest format 3 stores `[bucket, hash, rows, row digest]` per chunk, written only when every chunk has
  a digest (hand-built or old manifests keep their format byte for byte). The capture reuses a parent chunk
  without opening it when the rows hash the same, **except** for merge captures and for tables with
  tracking-log entries, where the same rows can belong to different records (a test proves an identical row
  deleted and re-inserted still gets a new identity). "Nothing to commit" compares states, not bytes, so the
  first commit after upgrading pgv is still "nothing to commit". Restore and verify also check each chunk's
  row digest. Measured in the test: a one-row change opens exactly one chunk.
* B: `doctor` checks each chunk once across the whole history (tested: no chunk is read twice), plus the row
  digest when present. It no longer recomputes whole-table fingerprints (that is reading everything again);
  `pgv verify COMMIT` still does that full end-to-end check.
* C: the in-place reload drops keys, UNIQUE/exclusion constraints, CHECKs and indexes, loads, and re-creates
  them like a restore. If PostgreSQL refuses (a view relies on a primary key), it keeps them and takes the
  slower path, same result (tested).
* **Bug found and fixed (from 4c objects):** views were created before the tables' keys, so a view that relies
  on a primary key (`SELECT id, name ... GROUP BY id`) could not be restored at all. Views, materialized views
  and BEGIN ATOMIC functions are now created after the keys and constraints, before the data-dependent steps.

**F3 (decision 54).** `pgv remote add NAME URI --encrypted` (and `pgv clone --encrypted`); `pgv remote keygen FILE`
makes a key file. `pgv/storage/encrypted.py` wraps the remote's raw store (folder or S3: both gained "write/read
these bytes under this name"): remote name = HMAC of the object's hash, bytes = AES-256-GCM with the remote
name as associated data, nonce derived from the object's hash under its own subkey. The remote repository keeps
a key check value (metadata migration v5). Tested against a real folder remote: round trip (full and partial
clone), no row text and no normal object name on the remote, wrong / missing / unexpected key refused, a
flipped bit and two swapped objects detected, a retried push writes nothing, a remote that already holds
unencrypted commits cannot be switched to encrypted. Not tested against S3 (no S3 server, as in 4e).

**F4 (decision 55, with your amendment).** `pgv key set TABLE CONSTRAINT` (and `pgv key list`) records the choice
in the metadata (migration v6); every commit records it in the schema object (`key_source`, written only when
used). The choice must be a UNIQUE constraint whose columns are all NOT NULL, on a table without a primary key.
A chosen key is a "hash" key: never renumbered. When the chosen constraint is later **removed or changed**
(renamed away, other columns, a column now nullable), every commit and `status` warns, naming the table and
the constraint; pgv keeps identifying rows by the recorded columns while they are still unique and not NULL,
and refuses the commit as soon as two rows share a key or a key column holds NULL. A table that gains a primary
key is reported (identities do not carry over to the new key). A key-less table without a choice is refused
with the list of usable constraints. Tested: round trip, identities kept, merge (including a natural-key
collision), every warning and refusal above; 7 planted bugs.

**F5 (decision 56).** Two new kinds in the schema-object framework: `type` (composite and user-defined range
types, in a new first phase right after the enums, ordered by their dependencies) and `aggregate` (with the
functions, ordered after the ones it is built from). Supported: composite types whose fields have versionable
types (nested composites, enums, ranges, arrays of these); range types over versionable subtypes, with a
non-default operator class or a built-in SUBTYPE_DIFF; ordinary aggregates with SFUNC, STYPE, FINALFUNC (and
EXTRA/MODIFY), COMBINEFUNC, SSPACE, INITCOND and PARALLEL. Refused with a clear message: a composite with a
domain field, a range with a CANONICAL function (C only) or a schema SUBTYPE_DIFF function, ordered-set,
moving-window, serialising and sort-operator aggregates. The constructor functions PostgreSQL makes for a
range type are not captured separately (they come back with the type). A rebuild now drops each phase in
reverse dependency order (an aggregate before the function it is built from). Tested: restore with
behaviour probes, a composite primary key, arrays, a view over the aggregates, a merge that rebuilds,
a conflicting type; 5 planted bugs.
