# Phase 4 specification (reliability and scale)

STATUS (2026-11-28): **APPROVED by the user** (decisions 37-43). **4a BUILT** on branch `phase-4`;
4b (measurement) not started. Findings while building 4a are listed at the end of this file.
Decisions 37-43 are listed in section 7 and in docs/decisions.md as "Approved (Phase 4)".

plan.md section 13, Phase 4: crash recovery; garbage collection by object reachability; large-table
chunking benchmarks; more PostgreSQL types and schema objects; optional trigger/logical-decoding
identity tracking; remote repositories and partial clone.

## 0. Why Phase 4 is split (decision 37)

These six items are independent of each other and very different in size and risk. Building them as
one phase would mean one enormous review. Proposal: five sub-phases, each with its own design
details, acceptance tests and approval gate, in this order:

| Sub-phase | Contents | Why this order |
|---|---|---|
| **4a Reliability** | garbage collection, `doctor` (crash leftovers), long-capture controls, non-superuser tests | Everything built so far leaves debris on failure and has never run without superuser rights: fix before growing |
| **4b Measurement and scale** | benchmarks at 1M and 10M rows for every command, then only the optimisations the numbers demand | Phase 0 measured on a 1-CPU sandbox; nothing since has been measured at all |
| 4c Breadth | composite and non-integer keys, more types, more schema objects | Needs design decisions of its own (section 5) |
| 4d Identity tracking | optional triggers (or WAL) to see delete+reinsert and key changes exactly | Modifies the user's database: opt-in design needed |
| 4e Remote repositories | S3-compatible object store, push / fetch / clone, partial clone | New dependency and a network failure model |

This document details **4a and 4b**. Sections 5-6 only list the questions 4c-4e must answer; each gets
its own spec when we reach it. You may reorder 4c-4e.

## 1. Garbage collection (4a, decision 38)

Failed commits and merges, `branch -d --force`, and abandoned working databases leave objects that no
branch can reach. They are harmless but take disk space.

* **Mark:** every commit reachable from any branch head or any worktree base (walking parents through
  commit objects), and every object their manifests reference (schema, chunks, manifest, commit).
* **Sweep:** delete objects that are NOT marked AND whose file is older than a grace period
  (default 24 hours).
* **Why the grace period and a lock are both needed:** a commit in progress writes its objects
  BEFORE it publishes. Without protection, GC could delete a chunk that a commit about to publish
  refers to. Two guards:
  1. a **GC lock** (a PostgreSQL advisory lock in the metadata database): commits, merges and restores
     hold it in SHARED mode from their first object write until publishing; `gc` holds it EXCLUSIVE
     while sweeping, so the two never overlap;
  2. reusing an existing object (`put` of identical content) refreshes its file time, so the grace
     period always counts from the last use.
  The commit protocol's "check every object exists before publishing" stays as a third line of defence.
* **Safety of deletion:** `pgv gc` only REPORTS what it would delete (count, bytes, the newest
  unreachable commit). `pgv gc --apply` deletes. Deleted objects cannot be recovered; a commit that no
  branch reaches (e.g. after `branch -d --force`) is gone after GC, and the report says so.
* Cost: reads every reachable commit and manifest (small objects), lists every object file.

## 2. Crash leftovers: `pgv doctor` (4a, decision 39)

Reports, and with `--repair` fixes only what is safe to fix:

| Leftover | Found by | `--repair` |
|---|---|---|
| journal operations still "running" long after their process died | started_at older than a limit, no session holding the operation's advisory lock | marked "abandoned" |
| `.tmp-*` files in the object store | name + age | deleted when older than the grace period |
| scratch merge databases (`*_merge_*`) | names recorded in the merge journal entry | dropped |
| working databases that no longer exist, or were re-created | worktree binding check | reported only (`worktree remove` unregisters) |
| damaged or missing objects of reachable commits | offline verify of every reachable commit | reported only (cannot be repaired from one copy) |
| a merge published but its working database not updated | base != head | reported, with "run `pgv update`" |

`doctor` never touches user data and never deletes objects (that is `gc`'s job).
To make the scratch-database row exact, merges record the scratch database's name in their journal
entry before creating it.

## 3. Long captures (4a, decision 40)

A capture holds one REPEATABLE READ snapshot for its whole duration, and while it is open PostgreSQL's
VACUUM cannot clean up row versions newer than the snapshot (context section 6). So:
* progress output per table (rows read so far) for `commit`, `status`, `diff`, `merge`;
* `--timeout` (statement_timeout for the capture); default: none, but a WARNING when a capture runs
  longer than 10 minutes;
* Ctrl-C is safe: the read-only transaction is rolled back, the journal entry marked failed, objects
  already written are left for GC; nothing is published.

## 4. Tests without superuser (4a, decision 41)

The Docker test login is a superuser (the official image makes its first user one), so nothing proves
pgv works for an ordinary user. Change: the tests connect as a new role with only LOGIN and CREATEDB;
a separate admin connection is used only for setup that genuinely needs superuser (creating a
tablespace or a foreign table, to finally test those two refusals). Any failure this reveals is a real
bug and gets fixed.

## 5. Measurement and scale (4b, decisions 42, 43)

A benchmark script (benchmarks/phase4_scale.py) builds databases of 1,000,000 and 10,000,000 rows
(a realistic mix: several tables, foreign keys, text and numeric columns, indexes) and measures, with
peak memory:

* commit: first, unchanged, 0.1% rows changed, 1% appended;
* status and diff after a small change;
* restore of the latest and of an old commit;
* merge with small changes on both sides (expected to be the slowest: Phase 3 loads and re-captures
  the whole merged database);
* checkout of a new branch; `update`; `gc`.

Results go to benchmarks/results/phase4_scale.md with the machine described. Optimisations are then
PROPOSED one by one, only where a number is clearly too slow; candidates already known:
* merge without the full scratch reload (build merged chunks directly and validate only changed rows
  plus constraint checks);
* parallel capture using one exported snapshot (`pg_export_snapshot`) shared by several readers;
* a template-database fast path for checkout (decision 18, open since Phase 0);
* `pgv rechunk TABLE` (decision 43): an explicit, rare rewrite of one table's chunks with a new width,
  for tables that outgrew the width fixed at their first commit (Phase 1 known limit).

Honest note: 10M rows on this laptop means several GB of database plus object store and runs of many
minutes; the benchmark will check free disk space first and refuse rather than fill the disk.

## 6. Questions for the later sub-phases (not decided now)

**4c Breadth.** (a) Non-integer and composite keys: Phase 1 refused them because UUID-prefix bucketing
needs a key->UUID map to find a row's chunk. A likely answer is bucketing by a HASH OF THE KEY with a
fixed bucket count (computable from the key alone); the cost is that appends scatter over all chunks
(E2 measured this pattern at 140x write amplification for UUID bucketing). Native UUID keys could also
serve directly as record identity (context section 2.6). Merge collisions on such keys cannot be
renumbered: always conflicts. (b) Which more types first (domains, money, ranges, composites...).
(c) Versioning views, functions and triggers as schema objects (text definitions, merged as whole
objects).
**4d Identity tracking.** Triggers in the user's database writing every insert/update/delete with old
and new key to a pgv-owned table, so delete+reinsert and key changes are seen exactly. Modifies the
user's database: strictly opt-in per table, with a clear uninstall. Alternative: logical decoding
(replication slot), which needs server configuration and can fill the disk if pgv stops reading.
**4e Remote repositories.** An S3-compatible object store (new dependency), `push` / `fetch` /
`clone`, partial clone (fetch only the objects of commits you check out), and what happens when the
network fails halfway (objects are content-addressed, so a retry simply continues).

## 7. Decisions to approve

| # | Decision | Recommendation |
|---|----------|----------------|
| 37 | Phase 4 split into sub-phases 4a-4e with separate approval; 4a then 4b first | Yes |
| 38 | GC: mark from branches and worktree bases, sweep unreachable objects older than 24 h; GC lock (shared for writers, exclusive for gc); reused objects refresh their time; `gc` reports, `gc --apply` deletes | Yes |
| 39 | `pgv doctor` reports crash leftovers; `--repair` only marks abandoned operations, deletes old temp files and drops recorded scratch databases | Yes |
| 40 | Long captures: progress, optional `--timeout`, warning after 10 minutes, Ctrl-C safe | Yes |
| 41 | Tests run as a non-superuser (LOGIN, CREATEDB); admin connection only for setup that needs it | Yes |
| 42 | Benchmarks at 1M and 10M rows for every command; optimisations proposed one by one from the numbers | Yes |
| 43 | `pgv rechunk TABLE` only if 4b shows tables outgrowing their width | Yes |

## 8. Acceptance tests for 4a

1. GC deletes exactly the unreachable objects older than the grace period, and every reachable commit
   still restores and verifies afterwards (independent check: restore + fingerprint).
2. A commit that writes its objects while GC runs is never left pointing at a deleted object (GC lock,
   tested with two threads and a barrier, like Phase 1's racing writers).
3. `gc` without `--apply` changes nothing on disk.
4. `doctor` finds each leftover of section 2 after it is planted (killed operation, temp file, scratch
   database, missing worktree database, damaged object, unfinished merge), and `--repair` fixes exactly
   the safe ones.
5. Ctrl-C during a capture (simulated by cancelling the query) publishes nothing and is journaled.
6. The full suite passes when run as a non-superuser; the tablespace and foreign-table refusals are
   tested for real.

4b's "acceptance" is the benchmark report itself plus your decision on which optimisations to build.

## Findings while building 4a
* **Real bug, found only by running as an ordinary user:** `DROP DATABASE ... WITH (FORCE)` fails with
  "permission denied to terminate process" whenever PostgreSQL's autovacuum worker is busy in that
  database (it often is, right after a big load), because an ordinary role may not end another role's
  session. pgv uses it for scratch merge databases and `worktree remove`, so both could fail at random
  for normal users. Fixed in `connection.drop_database()`: fall back to a plain DROP (which asks
  autovacuum to stop, allowed for anyone) and retry briefly. Deterministic test + planted bug.
* **Robustness bug:** `doctor` walked history with the same code as `gc` and crashed on a damaged
  COMMIT object, i.e. on the very damage it is meant to report. It now walks tolerantly and reports an
  unreadable commit as a finding.
* Every commit, restore and merge now holds two PostgreSQL advisory locks for its whole life: an
  operation lock (so `doctor` knows exactly whether a "running" journal entry still has a live process;
  a crash ends the session, which frees the lock) and, for writers, the shared GC lock. The journal
  entry is finished while the locks are still held, so no live operation ever looks abandoned.
* Merges write the scratch database's name to their journal entry BEFORE creating it, so `doctor
  --repair` can find and drop it after a crash.

## Where the 4a code is
| Part | Code | Tests |
|---|---|---|
| Non-superuser setup, DROP fallback | scripts/setup_test_postgres.ps1, tests/conftest.py, connection.drop_database | integration/test_drop_database.py, test_schema_capture.py (tablespace, foreign table) |
| Operation and GC locks | core/metadata.py, core/repository.py (operation) | integration/test_gc.py, test_doctor.py |
| Garbage collection | core/gc.py, storage/local.py (iter_objects, delete, touch) | integration/test_gc.py |
| Doctor | core/doctor.py | integration/test_doctor.py |
| Long captures | core/snapshotter.py (progress, timeout, slow warning) | integration/test_capture_controls.py |
| CLI `gc`, `doctor`, `commit --timeout/-q` | cli/main.py | integration/test_cli_gc_doctor.py |
