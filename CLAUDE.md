# pgv: Git-like version control for PostgreSQL (schema + data)

Read first, in this order: docs/context.md, docs/plan.md (the user's original design, authoritative),
docs/decisions.md (decision log with status), docs/PHASE0_RESULTS.md (experiment results),
docs/PHASE1_SPEC.md (built: commit/restore/verify + CLI), docs/PHASE2_SPEC.md (built: diff, branches,
working databases), docs/PHASE3_SPEC.md (built: three-way merge), docs/PHASE4_SPEC.md (4a built: gc, doctor, capture
controls), docs/PHASE4CDE_SPEC.md (built: keys, types, schema objects, identity tracking, remotes; S3 untested),
docs/PHASE4F_SPEC.md (built: speed-ups, encrypted remotes, keyless tables, more objects), docs/PHASE5_SPEC.md
(built: team server, web UI in web/, merge requests, conflict resolution, CI; docs/CLI_JSON.md),
docs/PHASE6_SPEC.md (built 6a-6c: grouped refusals, test matrix, extensions, partitioned tables; 6d = Pagila
trial, docs/TRIAL_PAGILA.md). The user's guided tour: docs/HANDS_ON.md (scripts/demo_setup.py,
scripts/demo_env.ps1; re-run it after changing CLI output). Both PostgreSQL versions: `scripts/test_matrix.ps1` (16 on 55432, 18 on 55433).

## Rules (from the user; non-negotiable)
* Work incrementally, phase by phase. Explain what/why before building; stop for approval at gates.
* Never silently change a decision in context.md/decisions.md: explain and propose first.
* Real PostgreSQL integration tests, no mocks standing in for core behaviour. Tests need PGV_TEST_DSN
  (a server where the user can CREATE DATABASE); see tests/conftest.py. On this Windows machine:
  `scripts/setup_test_postgres.ps1 -Docker` (container pgv-test, port 55432; tests log in as the ORDINARY role pgv_app, PGV_TEST_SUPERUSER_DSN only for setup; use 127.0.0.1, not
  localhost, which hangs with Docker Desktop), then `.venv\Scripts\python.exe -m pytest`.
  S3 remote tests (skipped otherwise): `. .\scripts\setup_test_s3.ps1` in the same terminal (local SeaweedFS;
  MinIO's free edition is archived).
* Never guess identity: report ambiguity. Never publish an incomplete commit/merge. Never blind-replace
  integers: remap foreign keys via record identity. Never assume equal integer PKs on two branches are the same row.
* Refuse what cannot be versioned, with a clear error. Do not leave TODOs while claiming completeness.
* Logs must never contain passwords or row data.
* The user is learning: explain important mechanisms and PostgreSQL internals in plain, non-jargony language,
  and be honest about limits and cost.

## Working habits that paid off
* Run a mutation check: plant the bug a test is meant to catch and confirm the test fails.
  Add each one to scripts/mutation_check.py and run it after every step.
* Git: `main`, one branch per phase (`phase-1`), feature branches `phase-1-<feature>` merged into the
  phase branch. Never add a Claude co-author line. Merge a phase into main only after the user approves.
* Pin the session (DateStyle ISO, IntervalStyle iso_8601, extra_float_digits 1, bytea hex, TimeZone UTC,
  UTF8): unpinned text differs and silently breaks fingerprints (pgv/postgres/connection.py).
* Sequences ignore transaction snapshots: read them after the table data.
* Verify with an oracle independent of pgv's own logic (e.g. SQL join on note columns in the scenario tests).

## Layout
pgv/{core,postgres,merge,storage,cli}, tests/{unit,integration}, benchmarks/, docs/. (The Phase 0
in-memory merge code, pgv/identity, was retired in favour of pgv/merge/three_way.py: decision 36.) Python 3.11+,
psycopg 3, Typer, pytest, SHA-256, local filesystem object store.
