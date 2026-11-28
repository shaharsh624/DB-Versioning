# Phase 0 results — all experiments

Environment: PostgreSQL 16.15, Python 3.12, psycopg 3.3, **1 CPU / 4 GB sandbox**.
Absolute speeds will differ on your machine; the ratios are what matter.
**56 automated tests pass** (unit + integration against real PostgreSQL).

> **Note (2026-11-28):** the experiment CODE for E3, E4 and E5 (in-memory snapshots: `pgv/identity`,
> `pgv/merge/data_merge.py`, `pgv/postgres/restore.py`) was retired after Phase 3 re-implemented the
> same rules on chunks and reproduced the scenarios (decision 36). The results below still stand; the
> live tests for them are tests/integration/test_three_way.py and test_phase3_acceptance.py. Phase 3
> also found and fixed a hole in the E5 shared-sequence rule (see docs/PHASE3_SPEC.md, findings).

## Verdicts

| # | Question | Verdict |
|---|----------|---------|
| E1 | Can every supported value be saved and restored exactly? | **Yes.** Needs a fixed ("pinned") session format. |
| E2 | How should tables be split into stored pieces? | **Yes, but the earlier choice changes** (see D5). |
| E3 | Two branches create the same integer keys: merge safely? | **Yes**, including merging a second time. |
| E4 | Tables referencing themselves or each other? | **Yes**, with a small loader change (done). |
| E5 | Sequences and identity columns? | **Yes, after fixing 3 real gaps** the tests found (done). |
| E6 | Is creating/restoring a database fast enough? | **Yes**: ~1.6 s per million rows, same as `pg_restore`. |
| E7 | Is Python fast enough? | **Yes** for ~1M rows/table; **memory** needs a streaming design. |

## E4 — tables that reference themselves or each other
* A table pointing at itself loads fine in any row order (PostgreSQL checks foreign keys at the end of the COPY).
* Two tables pointing at each other have no valid load order. The loader now drops only the circular foreign keys, loads, and re-adds them with their original definition. Re-adding re-checks every row; it all happens in one transaction, so a failure rolls back everything including the constraint change. Tested with normal and `DEFERRABLE INITIALLY DEFERRED` constraints (both come back validated and with the same flavour).
* A merge with a cycle, a self-reference and colliding keys (Ben 7 -> 9, Ops dept 4 -> 5, Bea's manager follows Ben) produced a database where every manager/department/head is who it should be, and re-capturing it reproduced the planned identities exactly.
* `ON UPDATE CASCADE`: changing a parent's key makes the parent look like a new record. It is **flagged with a warning**, not silently accepted.

## E5 — sequences and identity columns (three gaps found and fixed)
1. Only sequences owned by a primary key were captured. Standalone sequences, shared sequences and unused ones were lost, so a restore would have given wrong "next numbers". **Now every sequence in the schema is captured** with exact `last_value` and `is_called`.
2. A key defaulting to `nextval('shared_seq')` could not get a new number on collision. **Now detected through the column default.**
3. Two tables sharing one sequence each kept their own counter and could hand out the same number twice. **Now one running counter per sequence** (test fails if this rule is broken).

Also verified: `GENERATED ALWAYS` identity columns accept their original values during restore; deleted high numbers are never reused (gap sequence stays at 10 even though the highest row is 5); an unused sequence still starts at 1; a `MINVALUE 500` sequence unused on both sides is left untouched (calling `setval(499)` would be illegal); a sequence read during capture can only be *ahead* of the captured rows, never behind. A collision on a key with no sequence is reported (`KeyAllocationError`), not guessed.

## E2 — splitting tables into stored pieces (500,000 rows, 104 MB)
Full tables: `benchmarks/results/e2_chunking.md`.
* **Small edits favour small pieces**: changing 50 random rows stores 54 MB with ~1.6 MB pieces but 1.5 MB with ~6 KB pieces. The floor is the per-commit index (one line per piece).
* **Assigning rows by permanent ID is bad for the most common patterns**: appending 1% new rows rewrote nearly every piece (140x amplification vs 1x for key ranges); editing the newest rows 100x vs 1x.
* Key ranges (fixed key width) match uuid-bucketing on random edits and win massively on appends/recent edits. Content-defined boundaries match key ranges on those patterns but were ~2x worse on random edits (uneven piece sizes) without extra tuning.
* Compression: zlib level 1 shrank pieces 3.7x (real benchmark data: 1.9x), SHA-256 runs at 1.8 GB/s so hashing is not a cost.
* Changing the *number* of pieces later rewrites the whole table, so it must never be needed for normal growth.

## E6 — restore and creation speed (1,000,000 rows, 3 tables, 3 foreign-key/primary-key sets, 3 indexes, 119 MB)
| Operation | Time |
|---|---|
| `CREATE DATABASE ... TEMPLATE` (default) | 0.30 s |
| `CREATE DATABASE ... TEMPLATE ... STRATEGY file_copy` | 0.13 s |
| `pg_dump -Fc` / `pg_restore` (standard tools, baseline) | 1.83 s / 1.62 s |
| pgv restore, **tables bare -> COPY -> add keys/indexes/FKs** | **0.75 + 0.25 + 0.42 + 0.21 = 1.63 s** |
| pgv restore, constraints and indexes created **first** | 7.20 s (4.4x slower) |

Restoring from stored data costs the same as `pg_restore`. Creating the constraints after loading is 4.4x faster than loading into a fully constrained table, and the add-constraint step also re-validates all rows.

## E7 — is Python fast enough? (same 1,000,000 rows)
| Step | Time | Rate |
|---|---|---|
| Read + parse every value (E1 style) | 1.98 s | 505k rows/s |
| Fingerprint (encode + sort + SHA-256) | 0.93 s | 1.1M rows/s |
| **Raw COPY lines**: read + assign identity + bucket | 3.12 s | 321k rows/s |
| Build pieces + hash + compress + fsync'd write (1,217 pieces) | 1.15 s | |
| **Whole first commit** | **4.27 s** | 234k rows/s |
| Commit with **no change** | 1.77 s, **0 new objects**, identical manifest | |
| Commit after 1,000 updates + 5,000 inserts | 2.05 s, 409 of 1,221 pieces rewritten (9.6 MB of 33.6 MB) | |
| Rebuild identity map from the last commit | 0.38 s | |
| Restore from raw pieces | 0.75 s | 1.3M rows/s |
| Restore via E1 format (decode 0.92 s + load 0.82 s per ~1M rows) | ~2.3 s | |
| Parse raw lines to rows (only for changed rows in merge/diff) | | 477k rows/s |
| Peak memory, parsed approach / raw approach | 416 MB / 336 MB | ~0.4 KB per row |

Source and both restored databases were **byte-for-byte identical** (verified by sorted-line fingerprints). Three commits took 43 MB instead of 101 MB (57% saved by sharing identical pieces).

Findings: raw lines make restore ~3x faster and remove the decode code; capture is the dominant cost (reading the whole database every commit is unavoidable in snapshot mode); the 1,000-update commit rewrote 29% of the storage because 32 KB pieces are too big for scattered edits (E2 again); and **keeping a whole table in Python memory costs ~0.4 KB/row, i.e. ~4 GB for 10M rows**, so Phase 1 must stream pieces to disk instead of building whole tables in memory.

## What remains unproven (be aware)
* **Schema changes between commits and schema merge** — the largest remaining risk; Phase 1/2.
* Composite primary keys, tables without primary keys, foreign keys to non-key columns, non-integer key collisions (reported, not resolved).
* Unique natural-key clashes (e.g. two "Carol"s) are caught by PostgreSQL at load time and leave the database untouched, but are not yet a readable pgv conflict.
* Crash safety of the object store and branch pointer (object written, pointer not moved) — needs the Phase 1 code.
* Raw COPY text across different PostgreSQL major versions (restore should be fine; to be safe stamp the version in the commit and verify the fingerprint after restore).
* Views, functions, triggers, extensions, roles, partitioned tables, very large values, concurrent writers during capture.
* Numbers come from a 1-CPU sandbox with fast disk; real disks and networks will be slower.
