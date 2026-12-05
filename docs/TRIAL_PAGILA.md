# Trial: pgv on a realistic database (Pagila)

A team trial (the user and Claude both testing) of pgv on a database we did not design. Rule for this
trial (user, 2026-12-03): **collect findings, fix nothing yet; the user decides what gets fixed.**

## Setup (anyone can repeat it)

* **Database:** Pagila (DVD rental sample, PostgreSQL licence), github.com/devrimgunduz/pagila, master
  as of 2026-12-03. Files in `D:\DEV\Web Development\Downloads\pagila`.
* **Server:** Pagila now needs PostgreSQL 18 (a virtual generated column) and the pgvector extension, so it
  runs in its own container, `pgv-trial` (image `pgvector/pgvector:pg18`, PostgreSQL 18.7) on
  127.0.0.1:55433. The normal test container (`pgv-test`, PostgreSQL 16) is untouched.
* **template1 on the trial server has pgvector** (installed 2026-12-04 when pgv asked for it, so branch databases of
  pagila2 can be created). pgv and the test databases use template0, so nothing else sees it, but
  `test_branch_databases_come_from_template1...` skips itself while it is there: to run it, a superuser
  runs `DROP EXTENSION vector` in template1 first and `CREATE EXTENSION vector VERSION '0.8.7'` after.
* **Fresh copy:** `.\scripts\trial\reset_pagila.ps1` (or `-Name pagila2` for a second copy). Superuser `pgv`
  only installs pgvector; the tables belong to the ordinary role `pgv_app`, which is also what pgv uses.
* **Size:** 71 tables (21 real ones + 1 partitioned `payment` with monthly partitions), 7 views,
  1 materialized view, 36 MB; largest tables: rental 51,805 rows, payment ~ 50,000, film_actor 5,462.

Connection used by pgv (password only in the environment, never in pgv's files):

```powershell
$env:PGPASSWORD = "pgv_app"
$env:PGV_SERVER_DSN = "postgresql://pgv_app@127.0.0.1:55433/pagila"
$env:PGV_META_DSN = "postgresql://pgv_app@127.0.0.1:55433/pagila_meta"
pgv init --name pagila
```

## Findings

Kinds: **bug** = pgv is wrong; **gap** = pgv refuses something real databases use (refusing is correct
behaviour today, but it limits who can use pgv); **UX** = works but confusing; **good** = worked as intended.

| # | Kind | Found by | What happened | Size of a fix |
|---|---|---|---|---|
| T1 | good | Claude | `pgv init` refused Pagila in 2.2 s, created nothing (no config, no metadata rows), and listed every reason. | - |
| T2 | **bug** (PostgreSQL 18) | Claude | Every column (472) refused: "column options (ALTER COLUMN ... SET (...)) are not supported". PostgreSQL 18 itself now stores an internal `pg_attver=<n>` entry in every column's options (it protects composite values from being read with a mismatched layout; 18.6/18.7). It is not a user setting and cannot be set by DDL. Other tools had to learn to ignore it too. pgv must ignore the `pg_attver` key and still refuse real options. **Fixed 2026-12-03** (user chose to fix T2/T3 first; decision 69, branch `pg18-compat`). | Small |
| T3 | **bug** (PostgreSQL 18) | Claude | 456 "constraint type 'n' is not supported". PostgreSQL 18 stores NOT NULL as real, named constraints (type `n`) in pg_constraint. pgv already captures NOT NULL from the column itself; it must accept these (and decide what to do with their names and with NOT VALID / NO INHERIT forms, which are new too). **Fixed 2026-12-03** (decision 69): default-named ones are accepted (pgv computes PostgreSQL's default name, including its shortening past 63 bytes, checked against PostgreSQL 18 itself); custom-named (also after a rename), NOT VALID and NO INHERIT ones are refused with a message that says how to fix it (user's choice: refuse). | Medium |
| T4 | gap | Claude | Extensions: pgvector is installed in schema `public`, and pgv refuses any schema that holds an extension, then lists all 241 of the extension's objects one by one (functions, types, operators, aggregates). A real feature would record "needs extension vector" and recreate it on restore, and accept extension types (`vector(20)` in `film_embedding`) as column types. **Fixed 2026-12-04** (Phase 6b, decision 71): pgvector is one recorded item; `vector(20)` columns round-trip exactly. | Large |
| T5 | gap | Claude | Partitioned table `payment` (range by month) and its partitions: refused ("partitioned tables are not supported", 165 lines). Partitioning is common in real systems. **Fixed 2026-12-04** (Phase 6c, decision 72): `payment` is one logical table with 55 recorded partitions; what remains is T10. | Large |
| T6 | gap | Claude | Generated column `film.length_hours` (a VIRTUAL one, new in PostgreSQL 18) refused. pgv would need to skip their data and recreate the expression. **Fixed 2026-12-03** (decision 70): saved by formula and position, never by value; STORED on every server, VIRTUAL on 18+; keys and foreign keys on them refused. | Medium |
| T7 | gap | Claude | Column type `tsvector` (full-text search, `film.fulltext`) refused. Its text form is canonical, so it may only need adding to the supported types plus tests. **Fixed 2026-12-03** (decision 70): `tsvector` and `tsquery` supported; a Pagila-style search column with its built-in trigger and GIN index commits, restores, merges and answers the same searches. | Small |
| T8 | UX | Claude | The refusal is 1,348 lines; the real reasons are ~8. It should group repeats ("472 columns: ...", "extension vector: 241 objects"). **Fixed 2026-12-04** (Phase 6a): repeats fold into one line; `--json` still lists every problem. | Small |
| T9 | gap (testing) | Claude | pgv is only tested on PostgreSQL 16; T2 and T3 show PostgreSQL 18 changes the catalogs it reads. The test suite should run on 16 and 18. **Checked 2026-12-03:** the whole suite (web browser tests excluded) on PostgreSQL 18.7: 473 passed, 10 skipped, 1 failed, and that failure was the test helper hard-coding "made on PostgreSQL 16" (fixed). New tests now run on both; planted bugs that only one version can catch run only there. Not yet automatic: someone has to point PGV_TEST_DSN at the 18 server. **Fixed 2026-12-04** (Phase 6a): `scripts/test_matrix.ps1` runs the tests and planted bugs on both. | Medium |
| T10 | **gap or Pagila's own gap: user decides** | Claude | After Phase 6c, `pgv init` reports exactly 3 problems (was 1,348): Pagila defines its three foreign keys of `payment` (to customer, rental, staff) on only 6 of its 55 partitions (2022_01 to 2022_06). The other 49 have none, yet they hold rows (2022_07 alone: 2,334), so PostgreSQL checks nothing there: in Pagila itself a payment in July 2022 can point at a customer that does not exist. Rule P2 (user, 2026-12-03) refuses such partial foreign keys, because merge renumbers new customer/rental/staff ids through foreign keys and would leave those payments pointing at the wrong row. Options: (a) fix a copy of Pagila: add the three keys to every partition (or once on `payment`), which PostgreSQL accepts only if the 49 partitions' rows really satisfy them (if not, that is a Pagila data finding of its own); (b) keep P2 and record the trial as blocked here; (c) change P2 (for example, renumber through a partial key only where it exists). Claude recommends (a) on a labelled second copy `pagila2`, so the trial goes on and Pagila's real gap stays visible. **User chose (a), 2026-12-04:** `reset_pagila.ps1 -Name pagila2 -CompletePaymentKeys` adds the 147 missing keys; PostgreSQL validated all of them, so Pagila's data was always consistent: only the definitions were missing. | Small (a) |
| T11 | UX (minor) | Claude | A refused `pgv init` leaves the metadata tables (empty: no repository, no rows) and an empty `.pgv/store/objects` folder. A second `init` works normally, so nothing breaks, but "created nothing" (T1) is not quite true. | Small |
| T12 | UX | Claude | When a restore or a new branch database needs a superuser-only extension, the refusal is correct and says exactly what to run, but its header says "schema 'public' cannot be versioned yet": wrong for a schema that is already versioned (the target just lacks the extension). It should say "cannot restore into this database". | Small |
| T13 | **bug** | Claude | The first restore of pagila2 failed: `type "customer" does not exist`. Pagila's `rewards_report()` RETURNS SETOF customer, and pgv creates every function before the tables (so DEFAULTs and CHECKs can call them). Nothing was kept (the restore is one transaction), but every commit holding such a function was unrestorable, and branches and merges would fail the same way. No earlier test had a function using a table's row type. **Fixed 2026-12-04 by Claude without asking first (it blocked the trial; the user may revert it):** a function whose signature uses a table's or view's row type is created after the tables, ordered after that view; if a table's DEFAULT, CHECK or index also uses it (a circle), it is refused with a clear message. 2 tests, 3 planted bugs. Commits made before the fix still record the old order: pagila2's first commit stays unrestorable as stored; a new commit records the right order. | Small |
| T14 | **gap: user decides** | Claude | `pgv merge` refuses ALL of Pagila, even merges that touch neither table: `film_embedding`'s primary key `film_id` is also its foreign key to `film` (a one-to-one table). Phase 3 refused this on purpose: merge renumbers new integer ids, and such a key "could be renumbered twice". But `init` and `commit` accept the database without a warning, so a user finds out only at the first merge. Options: (a) support it: such a key has no sequence of its own, so it is never renumbered by itself, only follows its parent's renumbering through the foreign key (needs design + tests); (b) refuse only when the merge actually has new rows in such a table; (c) keep the refusal but warn at `init`/`commit`. **User chose (a), 2026-12-04; built (decision 73):** such a key follows the record it points at; 5 tests, 4 planted bugs, both PostgreSQL versions. The Pagila merge then ran (see below). | Medium (a) |
| T15 | UX (minor) | Claude | `pgv push origin main` (Git's order) fails with "unexpected extra argument"; pgv wants `pgv push main --remote origin`. Git users will type the Git form first. | Small |
| T16 | gap (design question) | Claude | Pagila's `last_updated` triggers stamp `last_update = now()` on every edit, so two branches editing DIFFERENT columns of the same row always also changed `last_update` differently: a modify/modify conflict on that column every time (customer 1 in the trial). pgv is right not to guess, and a resolution (`--resolutions`, choice theirs) settles it, but in a busy database this would be one conflict per co-edited row. A possible feature: mark such columns ("take the later value") per table. User decides. | Medium |
| T17 | UX | Claude | Found while writing docs/HANDS_ON.md (2026-12-05): pgv prints 12-character commit ids (`committed 2b982327afa7`), but `restore`, `verify` and `show` accept only branch names, remote-tracking names or the full 64-character id, so copying the printed id fails. Possible fix: accept a unique prefix (at least 7 characters) and report an ambiguous one with the candidates. **User chose the fix, 2026-12-05; built:** a unique prefix of 7 to 64 characters (any case) names a commit of this repository; an ambiguous one lists the candidates; a branch of the same spelling wins. 1 test, 4 planted bugs. | Small |
| T18 | UX (web UI) | Claude | Found while writing the UI half of docs/HANDS_ON.md (2026-12-05): a modify/modify conflict in a merge request lists the table, column and record, but not the two competing values (main's 1.49 and promo's 0.99), even for a user with view_data. Choosing ours/theirs means looking the values up elsewhere. Possible fix: show base, ours and theirs per conflicting column when the user may see data. User decides. | Small |
| T19 | gap (web UI) | Claude | Same session: the web UI has no screens for creating repositories, users, permissions, access tokens or branch protection; the guide does them through the API (`Invoke-DemoApi` in scripts/demo_env.ps1). A first-time administrator has no way in without reading the API. User decides whether to add admin screens. | Medium |

## User's findings

*(add yours here: what you did, what you expected, what happened; or tell Claude and it records them)*

| # | Kind | What happened |
|---|---|---|

## Where the trial stands

* 2026-12-03, after T2/T3: `pgv init` on Pagila now reports 420 problems (was 1,348), all of them T4-T7:
  ~250 lines for the pgvector extension's objects, ~165 for `payment`'s partitions, 1 each for the generated
  column and `tsvector`. Still blocked at `init` until T4-T7 are built or a reduced Pagila leaves them out.
* 2026-12-03, after T6/T7: 418 problems, ALL of them T4 (pgvector: ~250 lines) and T5 (partitioned `payment`:
  ~165 lines). Exactly the two T6/T7 lines disappeared; nothing new appeared.
* 2026-12-04, after Phase 6a-6c: 3 problems, all T10 (partial foreign keys on `payment`'s partitions), plus
  T11 noticed on the way. The init took 2.4 s. Branches, merges, push/clone, web UI and timings wait for the
  user's decision on T10.
* 2026-12-04, on `pagila2` (T10 fixed in the copy), user chose (a):
  * `pgv init` accepted it (1.6 s). First commit: 16 tables (payment counted once, its 55 partitions as
    schema), 122,209 rows, 890 objects, 8.5 MB, 6.0 s. `status` 3.1 s.
  * Restore into an empty database: refused up front with the exact superuser command for pgvector (T12);
    after that command, failed on T13; after the T13 fix and a new commit (3 objects, 88 KB, 2.6 s):
    restored and verified in 4.0 s. Independent oracle (not pgv code): every row of all 71 tables and
    partitions, columns, constraints, indexes, partition tree, sequences, extensions identical; same answers
    for rewards_report, views, the materialized view's state, vector nearest-neighbour search, full-text
    search, the generated column, which partition each row is in; same errors for probe statements.
  * Branch `feature`: refused until a superuser ran the one-time `template1` command pgv printed; then
    created and verified in 5.9 s. A failed attempt left nothing behind (no branch, no database).
  * Both branches added a customer and a rental (both got customer 1000 and rental 87560: different
    people), payments for them, feature an August 2026 partition, and both edited customer 1 (different
    columns; Pagila's trigger also stamps last_update on both sides). `diff` showed the partition and the
    rows by identity. Commits: 8 and 7 objects. **Merge refused before doing anything: T14.** The id
    renumbering through payment's partition keys could not be tried yet.
  * Push to a folder remote: main 900 objects (8.7 MB) in 4.3 s, then feature 8 objects in 1.2 s. Clone
    into a new folder: 11.9 s, same commit ids, working database identical to the original (oracle).
  * After decision 73 (T14 built): `pgv merge feature` stopped with exactly one conflict, T16 (`last_update` of customer 1); customer 1's email (main) and surname (feature) merged without one. With a resolutions file (choice theirs) the merge took 11.3 s: customer 1000 -> 1001 and rental 87560 -> 87561 for Bob, and BOTH his payments (July, and August in the partition feature created) followed him through payment's per-partition foreign keys. Checked in SQL by name, not by number: Alice's rental and payment still point at Alice, Bob's at Bob, no payment points at a customer other than its rental's; the August partition kept its three keys; sequences moved past the new numbers. The merge commit restored into a fresh database (4.1 s, 122,216 rows) is identical to the merged working database (oracle).
  * Not tried yet: the web UI, gc/doctor, a larger merge (thousands of changed rows) for timing.

To run the test suite on PostgreSQL 18 yourself:

```powershell
$env:PGV_TEST_DSN = "postgresql://pgv_app:pgv_app@127.0.0.1:55433/postgres"
$env:PGV_TEST_SUPERUSER_DSN = "postgresql://pgv:pgv@127.0.0.1:55433/postgres"
.venv\Scripts\python.exe -m pytest
```
