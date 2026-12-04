# Trial: pgv on a realistic database (Pagila)

A team trial (the user and Claude both testing) of pgv on a database we did not design. Rule for this
trial (user, 2026-12-03): **collect findings, fix nothing yet; the user decides what gets fixed.**

## Setup (anyone can repeat it)

* **Database:** Pagila (DVD rental sample, PostgreSQL licence), github.com/devrimgunduz/pagila, master
  as of 2026-12-03. Files in `D:\DEV\Web Development\Downloads\pagila`.
* **Server:** Pagila now needs PostgreSQL 18 (a virtual generated column) and the pgvector extension, so it
  runs in its own container, `pgv-trial` (image `pgvector/pgvector:pg18`, PostgreSQL 18.7) on
  127.0.0.1:55433. The normal test container (`pgv-test`, PostgreSQL 16) is untouched.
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
| T10 | **gap or Pagila's own gap: user decides** | Claude | After Phase 6c, `pgv init` reports exactly 3 problems (was 1,348): Pagila defines its three foreign keys of `payment` (to customer, rental, staff) on only 6 of its 55 partitions (2022_01 to 2022_06). The other 49 have none, yet they hold rows (2022_07 alone: 2,334), so PostgreSQL checks nothing there: in Pagila itself a payment in July 2022 can point at a customer that does not exist. Rule P2 (user, 2026-12-03) refuses such partial foreign keys, because merge renumbers new customer/rental/staff ids through foreign keys and would leave those payments pointing at the wrong row. Options: (a) fix a copy of Pagila: add the three keys to every partition (or once on `payment`), which PostgreSQL accepts only if the 49 partitions' rows really satisfy them (if not, that is a Pagila data finding of its own); (b) keep P2 and record the trial as blocked here; (c) change P2 (for example, renumber through a partial key only where it exists). Claude recommends (a) on a labelled second copy `pagila2`, so the trial goes on and Pagila's real gap stays visible. | Small (a) |
| T11 | UX (minor) | Claude | A refused `pgv init` leaves the metadata tables (empty: no repository, no rows) and an empty `.pgv/store/objects` folder. A second `init` works normally, so nothing breaks, but "created nothing" (T1) is not quite true. | Small |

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

To run the test suite on PostgreSQL 18 yourself:

```powershell
$env:PGV_TEST_DSN = "postgresql://pgv_app:pgv_app@127.0.0.1:55433/postgres"
$env:PGV_TEST_SUPERUSER_DSN = "postgresql://pgv:pgv@127.0.0.1:55433/postgres"
.venv\Scripts\python.exe -m pytest
```
