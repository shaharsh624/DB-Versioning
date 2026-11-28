# Phase 2 specification (diff, branches, isolated working databases)

STATUS (2026-11-28): **BUILT** on branch `phase-2` (steps A-D), approved design (decisions 19-26).
All seven acceptance tests pass (tests/integration/test_phase2_acceptance.py). Awaiting the user's
review before `phase-2` is merged into `main`.
Decisions 19-26 below are recorded in docs/decisions.md as "Approved (Phase 2)".

Scope from plan.md section 13, Phase 2: schema diff, data diff by record identity, branch references,
isolated working databases, checkout and branch switching, basic identity registry lifecycle.
Out of scope (Phase 3): merge base, three-way merge, PK remapping on merge, updating a stale working
database. Out of scope (Phase 4): template-database fast checkout, garbage collection.

## 0. A Phase 1 limitation this phase must fix first (important)

Phase 1 commits always use the branch HEAD as the parent. That is right while one database feeds a
branch. With two working databases on one branch it silently loses work:

1. databases X and Y both start from commit C1 on `main`;
2. Y commits C2 (adds row r);
3. X commits: parent = head = C2, but X's content came from C1 and has no r.
   C3 is published and **r is gone from `main`**, although history still shows C2.

Acceptance test 4c of Phase 1 even does this (the losing writer retries on top of the winner).
It is safe in Phase 1's intended use (one source database per repository), but not with branches.

**Fix (decision 19):** every working database records its BASE commit (the commit its content came
from). A commit's parent is the working database's base, and publishing requires the branch to still
be at that base (the existing compare-and-swap, with expected = base instead of "the head I read").
If the branch moved, the commit is refused with a clear message; bringing a stale working database up
to date needs a merge, which is Phase 3. Until then the user can check out the new head into a fresh
database.

## 1. Working databases ("worktrees")

Plan section 8 / context 2.5: each branch is worked on in its OWN PostgreSQL database.

* A **worktree** = one PostgreSQL database + the branch it belongs to + its base commit.
  Recorded in a new metadata table `pgv_meta.worktrees` (migration v2):
  `(repository_id, name, server, database, database_oid, branch, base_commit, created_at)`.
* **Decision 20: one database per branch.** `pgv checkout other` never overwrites the current
  database; it switches the folder to the other branch's database, creating it (restore of that
  branch's head) the first time. Rejected alternative: one database per folder, re-restored on each
  switch: simpler, but a switch would destroy the database and anything uncommitted in it.
* **Decision 21: pgv creates working databases itself** on a configured server (needs CREATEDB, like
  the tests). Default name `<repo>_<branch>` (lowercased, non-alphanumerics -> `_`, max 63 bytes, a
  number appended if taken); `--database NAME` overrides. The server connection string follows the
  Phase 1 password rule (saved only without a password; else `PGV_SERVER_DSN`).
* **Decision 22: a worktree is bound to its database's OID.** PostgreSQL gives every database an
  internal number (OID). If a database is dropped and re-created under the same name it gets a new
  OID, and pgv refuses to treat it as the old worktree (it would otherwise commit unrelated content
  with the wrong base). Cost: one catalog query per command.
* The database given to `pgv init` becomes the first worktree, named `main`, on branch `main`.
  Existing Phase 1 repositories are upgraded the same way: that database is registered as worktree
  `main` with base = current head of `main` (it is the database those commits came from).
* The folder's `.pgv/config.toml` gains `worktree = "<name>"`: like git, the folder decides which
  working database the commands act on.

Protecting uncommitted work (decision 23):
* `pgv checkout` may always leave a worktree: with one database per branch nothing is overwritten,
  and the uncommitted changes stay in that database for later. It prints a reminder when the worktree
  being left is not clean. Checking "clean" costs a status scan (reads the whole database), so
  `--no-check` skips it.
* `pgv worktree remove NAME` DROPs the database only if it is clean, or with `--force`. It never
  removes the folder's current worktree, and never the worktree created by `init` without `--force`.
* `pgv branch -d NAME` refuses if a worktree still uses the branch, and refuses if the branch's head
  is not reachable from any other branch (its commits would become unreachable) unless `--force`.
  Objects are never deleted here (garbage collection is Phase 4).

## 2. Branch references

Already in Phase 1's `refs` table; Phase 2 adds the operations:
* create: `INSERT ... ON CONFLICT DO NOTHING`; an existing name is an error, never silently moved;
* list (marking the folder's current branch and each branch's worktrees);
* delete (rules above). Branch names: non-empty, no whitespace or control characters, no `..`,
  at most 200 characters.
* Tags are not part of this phase.

## 3. Schema diff (decision 24)

Compare two stored Schema objects (or a working database's freshly captured schema) structurally,
by NAME, and report:
* enums: added / removed / labels added or reordered;
* sequences: added / removed / any option changed (type, start, increment, min, max, cache, cycle,
  ownership);
* tables: added / removed; columns added / removed / type, default, NOT NULL or identity changed /
  column order changed; constraints and indexes added / removed / definition changed;
* primary-key column changed (this also changes record identity: reported as a warning).

Renames cannot be known from two snapshots: a renamed column or table shows as removed + added.
That is said explicitly in the output. **Phase 2 produces a readable diff only, no SQL migration
script**; generating safe ALTER statements is a separate problem (needed for schema merge, Phase 3).

## 4. Data diff by record identity (decision 25)

Rows are matched by RECORD UUID, never by key value (context 2.6):
* only in A -> deleted; only in B -> inserted; in both with different text -> updated, with the
  changed column names (lines parsed only for these rows, by `rawcopy.parse_line`);
* same UUID, different key -> "key changed" (cannot happen in linear history; can after a Phase 3
  merge renumbering);
* same key, different UUID -> "different records share key N". Between two branches this is exactly
  the collision a merge will have to renumber (the Staff #8 case), so it is shown separately.

How it stays cheap: chunk objects present in BOTH commits are skipped without reading them (identical
hash = identical rows). Only chunks that differ are decoded, so the work and memory are proportional
to what changed, not to the table size. Columns are compared by name, so after a schema change only
common columns are compared (added/removed columns are listed by the schema diff).

Limits, stated honestly:
* a change that rewrites a whole table (e.g. a type change that alters every value's text) makes the
  whole table "changed": diff then costs as much as reading the table;
* memory holds the changed rows; above a limit (default 1,000,000 changed rows, configurable) diff
  stops with `DiffTooLargeError` and suggests `--stat` (counts only, bounded memory per chunk);
* values are compared as PostgreSQL prints them, so `1.0` -> `1.00` (numeric scale change) is a change.

Diffing a working database (not yet committed) against a commit captures it like `status` does,
into a TEMPORARY object store that is deleted afterwards (the repository is never written).

## 5. Commands

```
pgv diff [A] [B] [--schema-only | --data-only] [--stat] [--table T] [--limit N]
         (no refs: working database vs its base; one ref: working database vs ref)
pgv show [REF]                       commit details + diff against its first parent
pgv branch                           list
pgv branch NAME [--from REF]         create
pgv branch -d NAME [--force]         delete (rules in section 1)
pgv checkout BRANCH [--no-check]     switch the folder to BRANCH's worktree (create it if needed)
pgv checkout -b NAME [--from REF] [--database DB]   new branch + new worktree
pgv worktree list
pgv worktree remove NAME [--force]
pgv commit -m MSG                    now commits the folder's worktree to ITS branch (no --branch)
```

## 6. Build order (each step: explain, implement, targeted tests + planted bugs; full run at the end)

A. Diff engine in the core: schema diff, data diff between two manifests, temporary store for
   working databases.
B. Worktrees: metadata migration v2, worktree registry, commit parent = base, OID binding,
   create/switch/remove, branch create/list/delete. Fix of section 0.
C. CLI commands for section 5.
D. Phase 2 acceptance tests (below), then the full suite and all planted bugs, then review.

## 7. Phase 2 acceptance tests (all against real PostgreSQL, judged by an independent oracle)

1. Schema diff between two commits reports exactly the changes made by a known DDL script
   (every kind in section 3), and nothing else.
2. Data diff equals an SQL oracle (`EXCEPT` queries between two restored databases): the same
   inserted, deleted and updated rows, and the right changed columns.
3. Two branches from one base each insert a Staff row that gets key 8: the diff between the branches
   reports two different records sharing key 8, and their allocations as separate inserts.
4. Isolation: a change made in one branch's database is invisible in the other's; each commit lands
   on its own branch with the right parent; switching back and forth loses nothing.
5. Lost update prevented (section 0): a commit from a stale worktree is refused, nothing is
   published, and the other branch's work is still on `main`.
6. Safety: `worktree remove` refuses a database with uncommitted changes; `branch -d` refuses a
   branch still in use or whose commits would become unreachable; a dropped and re-created database
   is not mistaken for the old worktree.
7. A diff above the row limit stops with DiffTooLargeError; `--stat` still works on it.

## 8. Decisions to approve

| # | Decision | Recommendation |
|---|----------|----------------|
| 19 | Commit parent = working database's base; refuse if the branch moved | Yes (fixes a real lost-update) |
| 20 | One PostgreSQL database per branch, never re-restore over a database | Yes |
| 21 | pgv creates working databases on a configured server, named `<repo>_<branch>` | Yes |
| 22 | Worktree bound to the database's OID | Yes |
| 23 | Uncommitted-work protection rules for checkout / worktree remove / branch -d | Yes |
| 24 | Schema diff is readable only; no SQL migration generation in Phase 2 | Yes |
| 25 | Data diff matches by record UUID, reads only differing chunks, 1M changed-row limit | Yes |
| 26 | `commit --branch` removed: a worktree commits only to its own branch | Yes |

## Clarifications made while building (step B)
* All worktrees of a repository live on ONE server: the server of the database given to `init`.
  pgv reaches it through one connection string and only swaps the database name per worktree.
* `worktree remove` of a database pgv did not create (the one given to `init`) only UNREGISTERS
  it; pgv never drops a database it did not create, even with `--force`. (Safer than section 1,
  which allowed `--force`.)
* New working databases are created from `template0` (guaranteed empty, unlike `template1`, which an
  installation may have filled), with the same encoding and libc locale as the init database, so text
  sorts and compares the same way. Databases using the ICU locale provider are refused for now.
* One worktree per branch is enforced by the metadata (primary key on branch).
* `checkout -b` is all or nothing: if creating or restoring the new database fails, the database is
  dropped and the new branch pointer is removed again.
* A server is identified by its `system_identifier` (readable by ordinary roles on PostgreSQL 16);
  if a server refuses that, pgv falls back to host and port.
* The low-level `Repository.commit(..., base=HEAD)` keeps Phase 1 behaviour for single-database use;
  everything that goes through a worktree passes its base.

## Where the code is
| Part | Code | Tests |
|---|---|---|
| Schema diff | pgv/core/schema_diff.py | integration/test_diff.py, test_phase2_acceptance.py (1) |
| Data diff, temporary store for working databases | pgv/core/diff.py | integration/test_diff.py, test_phase2_acceptance.py (2, 3, 7) |
| Worktrees, base rule, branches | pgv/core/worktrees.py, metadata.py (v2), repository.py | integration/test_worktrees.py, test_phase2_acceptance.py (4, 5, 6) |
| CLI | pgv/cli/main.py, config.py, render.py | integration/test_cli.py, test_cli_phase2.py |
