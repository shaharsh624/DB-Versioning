# Experiment E3 — identity, key collisions and foreign-key remapping

**Status:** passed. 27 tests in total (11 from E1, the rest E3), real PostgreSQL 16.
A deliberate bug (blind foreign-key replacement) was planted and the tests failed
as intended: "5 of 115 allocations point at the wrong record".

## Question
Can two branches that both create Staff #8 (and overlapping allocation ids) be
merged without losing a record, with every relationship still correct, and can
the branch keep working and merge a second time?

## What was built (reusable, not throwaway)
* `identity/reconciliation.py` — gives each row a permanent record UUID by
  comparing with the parent commit (same key = same record, new key = new
  record, missing key = deleted). Reads one REPEATABLE READ snapshot.
* `identity/logical.py` — "logical view" of a row: primary key dropped,
  foreign keys replaced by references to record UUIDs.
* `merge/data_merge.py` — three-way merge by record UUID on logical rows;
  reports add/add, delete/modify, modify/modify and dangling references;
  combines non-overlapping column changes.
* `identity/remapping.py` — turns the merged result back into real numbers.
* `postgres/restore.py` — loads a snapshot into a real database in one
  transaction, enforces constraints, re-reads and verifies fingerprints.

## Key finding: merge in identity space, then assign numbers
Comparing physical rows cannot work (Bob is #8 on his branch and #9 on main,
yet is the same person). So we merge on record UUIDs and only afterwards
write integers. This also makes merge order irrelevant to the logical result
(tested: A-into-B and B-into-A produce identical merged content; only the
numbers differ).

## Numbering policy (implemented and tested)
1. A record keeps the number it has on the OURS side.
2. A THEIRS-only record keeps its number if free, otherwise it gets the next
   number from the sequence (skipping any number already in use).
3. Foreign keys are written from record UUIDs, so only references to
   renumbered records change.
4. Each sequence ends at GREATEST(ours, theirs, highest key in use), so the
   next normal insert never reuses a number.
Scenario result: Patent 45, Trademark 57, Staff 9, Allocated Staff 115; Bob
8 -> 9; allocation ids 81-95 -> 101-115; next staff id 10, next allocation 116.

## Second merge (the dangerous case)
After B was merged, B kept working while still numbering Bob as 8. Merging
B's new work into main correctly used 9 for Bob, renumbered B's new
trademark (58 -> 59) and allocation (101 -> 116), and applied Bob's role
change even though Bob's number differs between the two sides.

## Bug found by the tests and fixed
A record in conflict is left out of the merged result, which made every row
pointing at it also look like a "dangling reference" (14 false conflicts
hiding the 1 real one). References to a record that is itself in conflict are
no longer reported separately.

## Sequences
Read AFTER the data, because sequences ignore the transaction snapshot and
show the live value; reading last guarantees the value is >= every id read.

## Known limits (not hidden)
* Snapshot-only capture cannot see "delete then re-insert the same key"; it
  looks like an update (a test documents this). Primary-key changes look like
  delete + insert; we WARN when the other values are identical, but cannot know.
* A unique natural key (e.g. staff.name) clashing between branches is not yet
  a pgv conflict. PostgreSQL rejects it when the merge result is loaded, and
  the failed load changes nothing (tested). Turning that into a readable
  conflict report is still to do.
* Not supported yet (fail with a clear error): composite primary keys,
  tables without primary keys, foreign keys to non-primary-key columns, a key
  column that is also a foreign key, non-integer key collisions, cycles
  between tables, sequences with increment other than 1, any schema change
  between commits.
* Not tested yet: self-referencing tables, GENERATED ALWAYS identity columns,
  ON UPDATE CASCADE, criss-cross merges with several merge bases, large tables.
* Sequences not attached to a primary key are not captured yet.
* Test branch databases are made with CREATE DATABASE ... TEMPLATE; the real
  checkout will build them from stored data (Phase 1). Speed is measured in E6.
