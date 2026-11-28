# Phase 3 specification (merge)

STATUS (2026-11-28): **BUILT** on branch `phase-3` (steps A-E), approved design (decisions 27-36).
All eight acceptance tests pass (tests/integration/test_phase3_acceptance.py). Awaiting the user's
review before `phase-3` is merged into `main`; decision 36 (retire Phase 0 merge code) is still to ask.
Decisions 27-36 are listed in section 9 and in docs/decisions.md as "Approved (Phase 3)".

Scope from plan.md section 13, Phase 3: common ancestor calculation, three-way schema and data merge,
integer primary-key collision detection and remapping, foreign-key rewrite, sequence synchronisation,
conflict reporting and resolution, two-parent merge commits, isolated validation before publishing.
It also closes the Phase 2 gap "a working database whose branch moved cannot commit" (`pgv update`).

## 0. What Phase 0 already proved, and why it cannot be used as it is

Phase 0 (E3/E4/E5, `pgv/identity`, `pgv/merge`) proved the RULES on whole in-memory snapshots:
merge in identity space (decision 8), "ours keeps its numbers, colliding theirs-only records get new
sequence values, sequences end at GREATEST" (decision 9), FK rewriting through record identities,
cycles, self-references, shared sequences. It holds every row of every table in Python memory
(~0.4 KB per row, E7), so it cannot run on real chunks. Phase 3 keeps the rules and the Phase 0
tests, and re-implements the mechanics on chunks so that unchanged rows are never parsed.

## 1. The merge, step by step

`pgv merge SOURCE` (in a folder on branch OURS):

1. **Preconditions.** OURS's working database is clean and up to date (base == branch head);
   otherwise refuse (commit, or `pgv update`). SOURCE resolves to commit THEIRS.
2. **Merge base** (decision 27): the best common ancestor of OURS and THEIRS, found by walking the
   commit OBJECTS (the source of truth). THEIRS already contained in OURS: "already up to date".
   OURS contained in THEIRS: fast-forward (decision 34). More than one best common ancestor
   ("criss-cross" history): refused with a clear message (a recursive merge is future work).
3. **Schema merge** (decision 30) produces the merged schema S, or a schema conflict.
4. **Data merge in identity space** (decision 28) produces, per table, the merged rows, streamed:
   * per key range, base/ours/theirs chunks with identical hashes are skipped unread;
   * for changed rows, the Phase 0 rules: changed on one side -> that side; changed on both ->
     column-level merge if they changed different columns (or the same column to the same value),
     else **modify/modify** conflict; deleted on one side and changed on the other ->
     **delete/modify** conflict; deleted on both -> deleted; inserted -> kept;
   * foreign-key columns are compared and carried by the IDENTITY of the row they point to, never by
     the integer: "staff_id 8" on ours and "staff_id 8" on theirs may be different people.
5. **Numbering** (decision 9, unchanged): every record keeps the number it has on ours; a record
   that exists only on theirs keeps its number if ours does not use it, otherwise it gets the next
   value of the key's sequence. Then every foreign key in a row taken from theirs is rewritten from
   the identity of its target, so only references to renumbered records change (never a blind
   "replace 8 by 9"). A collision on a key with no sequence: conflict (cannot allocate).
6. **Build and validate in an isolated scratch database** (decision 29):
   bare tables from S -> COPY every merged row -> **before** adding constraints, run SQL checks
   that turn violations into readable conflicts (duplicate primary keys or unique values, foreign
   keys pointing at nothing, failing CHECKs) -> add keys, indexes, CHECKs, foreign keys (PostgreSQL
   re-validates every row) -> set every sequence to its merged value.
7. **Capture** the scratch database as the merge commit's manifest, with every row's record UUID
   supplied from step 4 (so identities are exactly the merged ones, not new ones), parents
   (OURS, THEIRS). Verify it. Drop the scratch database.
8. **Publish** by compare-and-swap of OURS's branch (expected = OURS). If the branch moved meanwhile:
   nothing published.
9. **Update the working database** of OURS to the merge commit, in place (decision 32).

Nothing is published before step 8. Steps 8 and 9 are two transactions on two databases, so a
merge is NOT atomic as a whole: if step 9 fails, the merge commit is on the branch and the working
database is still at the old base; `status` says so and `pgv update` finishes it. Said plainly in
the output and the docs.

## 2. Foreign-key translation (the expensive part, kept small)

To compare or carry a foreign key by identity, pgv needs "which record has key k on side X". The
chunk for key k is found directly (bucket = k // width) and decoded once (small cache), so a lookup
costs at most one chunk read. Lookups happen only for rows that changed, never for unchanged rows.
Rows taken from ours need no translation at all (ours keeps its numbers).
FKs that reference non-primary-key columns cannot be translated this way: merge refuses such
schemas (decision 35; Phase 0 refused them too).

## 3. Schema merge (decision 30)

Object-level three-way merge over enums, sequences, tables, columns, constraints and indexes:
unchanged on one side -> take the other; changed identically -> fine; changed differently on both
(or removed on one side and changed on the other) -> **schema conflict**, merge refused.
Disjoint changes combine (ours adds a column to `staff`, theirs adds an index on `patent`).
Rows that lack a column of S (e.g. rows theirs inserted, when ours added the column) are loaded
WITHOUT that column, so PostgreSQL fills in the column's DEFAULT exactly as it would for an insert.
No ALTER script is generated: the scratch database is built from S directly.
Known limit: a column renamed on one side looks like drop + add (Phase 2 rule), so a rename on one
side and a change of that column on the other is reported as a conflict, not merged.

## 4. Conflicts and resolution (decision 31)

Default: the merge stops, nothing is published, and every conflict is listed with table, record
UUID, key on each side, kind, and the columns involved. Kinds: modify/modify, delete/modify,
schema, cannot-allocate-key, and from the scratch checks: duplicate key, duplicate unique value
(e.g. two branches both adding "carol@x"), dangling reference, failing CHECK.
`--prefer ours|theirs` resolves ONLY row conflicts (modify/modify, delete/modify) by taking that
side's row. Constraint violations always need a fix on one of the branches, then merge again.

## 5. Updating a working database in place (decisions 32, 33)

"Reset worktree to commit X" in ONE transaction on the working database, then verify:
* schema unchanged -> TRUNCATE the versioned tables and reload them from X's chunks (tables keep
  their identity, GRANTs and comments survive);
* schema changed -> drop and recreate the schema's versioned objects (the Phase 1 refusals
  guarantee the schema holds nothing else), then load. GRANTs/comments on them are lost (already
  warned about as not versioned).
Requires a clean working database. Uses a lock timeout so a busy database fails fast with a clear
message instead of hanging. Used after a merge, for fast-forwards, and by `pgv update` (fast-forward
a stale worktree to its branch head; a diverged one needs `pgv merge`).

## 6. Cost, stated honestly

A merge reads only changed chunks for the comparison, but the scratch build loads the WHOLE merged
database and captures it once: about one restore plus one commit (E6/E7: ~1.6 s + ~4 s per million
rows on the sandbox). The in-place update is another reload. Reusing unchanged chunks directly
(skipping the full load) is a Phase 4 optimisation, only if measurements ask for it.

## 7. Commands

```
pgv merge SOURCE [-m MSG] [--prefer ours|theirs] [--no-ff] [--dry-run]
          --dry-run: steps 1-6 only, report conflicts and counts, publish nothing
pgv update            fast-forward this folder's working database to its branch head
```

## 8. Build order and acceptance tests

Steps (targeted tests + planted bugs each; full suite and all planted bugs at the end):
A. merge base, fast-forward detection, in-place reset + `pgv update`;
B. schema three-way merge;
C. streamed data merge in identity space: row rules, FK translation, numbering, sequences;
D. scratch build with readable constraint conflicts, capture with given identities, publish;
E. CLI `merge`, `update`; then the acceptance tests:

1. **Staff #8 scenario** through real branches and working databases: Patent 45, Trademark 57,
   Staff 9, Allocated Staff 115; B's Staff 8 becomes 9, only its allocations follow it, references
   to base staff unchanged; checked by an SQL join on note columns (independent oracle); a SECOND
   merge round works too.
2. Cycles and self-references with colliding keys (E4 cases) merge correctly.
3. Sequences (E5 cases): shared and standalone sequences, gaps never reused, GREATEST rule.
4. Conflicts: modify/modify, delete/modify, dangling reference, duplicate unique value, all
   reported readably with nothing published; `--prefer` resolves the row conflicts only.
5. Schema: disjoint changes merge (rows inserted on the other side get the new column's DEFAULT);
   conflicting changes are refused.
6. A failure during validation publishes nothing and leaves the working database untouched.
7. After a merge the working database equals the merge commit (oracle fingerprint); fast-forward
   and `pgv update` work; criss-cross history is refused.
8. The merge commit has two parents, restores from the object store alone, and `verify` passes.

## 9. Decisions to approve

| # | Decision | Recommendation |
|---|----------|----------------|
| 27 | Merge base = best common ancestor from commit objects; criss-cross refused | Yes |
| 28 | Phase 0 merge rules, streamed per key range; FKs compared and carried by identity | Yes |
| 29 | Result built and validated in a scratch database; SQL checks give readable constraint conflicts | Yes |
| 30 | Object-level three-way schema merge; missing columns get PostgreSQL's DEFAULT; no ALTER scripts | Yes |
| 31 | Conflicts stop the merge; `--prefer ours/theirs` only for row conflicts | Yes |
| 32 | Working database updated in place after publishing (TRUNCATE+reload or rebuild); not atomic with publishing, said openly | Yes |
| 33 | `pgv update` fast-forwards a stale working database | Yes |
| 34 | Fast-forward when ours is an ancestor of theirs (no merge commit unless `--no-ff`) | Yes |
| 35 | Merge refuses FKs to non-primary-key columns, dirty or stale working databases | Yes |
| 36 | Phase 0's in-memory merge modules are retired only after Phase 3 passes the same scenarios (asked then) | Yes |

## Findings and clarifications while building (steps A-C)
* **A hole in the Phase 0 numbering rule, fixed (decision 12 now really holds):** with a sequence
  shared by several tables, a theirs-only key was checked for collisions only in ITS table. If the
  branches inserted into the tables in a different order, the same number could end up used twice
  (e.g. ours `b.4`, theirs `a.4`). Phase 0's own test passed only because both branches inserted in the
  same order. Collisions are now checked, and new numbers drawn, per SEQUENCE across all tables that
  use it. Planted bug "shared sequence checked per table only" proves the test catches it.
* Numbering example made explicit (Staff #8): A's new allocations are 81-95, B's are 81-100. Only B's
  81-95 collide and get 101-115; B's 96-100 are free on ours and keep their numbers (decision 9 says a
  theirs-only record keeps its number when ours does not use it). The total is 115 either way.
* The snapshotter accepts STRICT identity hints (table -> key -> record UUID) for rows the parent
  does not have: capturing a merge result keeps exactly the merged identities, and a row without a
  known identity is an error, never a silently invented UUID.
* Changed rows are held in memory during a merge (they are the merge); above 1,000,000 the merge stops
  with DiffTooLargeError. Rows unchanged on both sides are streamed from ours' chunks, never parsed.
* `update`/reset: the "rebuild" path uses DROP without CASCADE, so a view in another schema on a
  versioned table makes the update fail cleanly instead of dropping the view (tested, planted bug).

## Where the code is
| Part | Code | Tests |
|---|---|---|
| Ancestry, merge base | pgv/core/ancestry.py | unit/test_ancestry.py |
| In-place reset, `pgv update` | pgv/core/reset.py, worktrees.py | integration/test_update.py |
| Schema merge | pgv/core/schema_merge.py | unit/test_schema_merge.py, integration/test_schema_merge_pg.py |
| Data merge plan | pgv/merge/three_way.py | integration/test_three_way.py |
| Scratch build, readable constraint conflicts | pgv/merge/scratch.py | integration/test_merger.py |
| Orchestration (fast-forward, publish, update) | pgv/merge/merger.py | integration/test_merger.py |
| CLI `merge`, `update` | pgv/cli/main.py | integration/test_cli_merge.py, test_phase3_acceptance.py (1) |
| Acceptance 1-8 | (all of the above) | integration/test_phase3_acceptance.py |
