"""`merge`: bring another branch's work into this folder's branch (PHASE3_SPEC section 1).

    1  preconditions: this working database is clean and up to date
    2  merge base from the commit objects; "already up to date" / fast-forward
    3  schema merge                             (schema_merge.py)
    4  data merge in identity space, numbering  (three_way.py)
    5  build + validate in a SCRATCH database   (scratch.py), readable conflicts
    6  capture the scratch database with the merged identities, verify them
    7  publish the merge commit: moves the BRANCH only (compare-and-swap)
    8  reset the working database to it, THEN move its base

Why the base moves last: the base must always describe what the working
database really contains.  If step 8 fails, the branch is ahead of the
database, which is the ordinary "stale" state: committing is refused and
`pgv update` finishes the job.  Recording the base first and then failing
would make the old content look like uncommitted changes that, committed,
would undo the merge.

Steps 7 and 8 are two transactions on two databases: a merge is NOT atomic as
a whole (decision 32); every intermediate state is safe and recoverable.
Nothing is published before step 7; the scratch database is always dropped.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

import psycopg
from psycopg.conninfo import make_conninfo

from pgv.core.ancestry import Ancestry
from pgv.core.diff import DEFAULT_DIFF_ROW_LIMIT, Side, commit_side
from pgv.core.manifest import Commit, decode_commit, encode_commit, encode_manifest
from pgv.core.schema_merge import merge_schemas
from pgv.core.snapshotter import snapshot
from pgv.core.worktrees import Workspace
from pgv.errors import DataIntegrityError, ObjectNotFoundError, PgvError, RepositoryError
from pgv.merge.scratch import build
from pgv.merge.three_way import Remap, _Index, plan_merge
from pgv.postgres.connection import connect, server_major
from pgv.postgres.schema import chosen_keys_of
from pgv.storage.object_store import ObjectKind


class MergeConflictsError(PgvError):
    """The merge found conflicts; nothing was published."""

    def __init__(self, conflicts: list) -> None:
        self.conflicts = list(conflicts)
        super().__init__(f"the merge has {len(self.conflicts)} conflict(s); nothing was published")


@dataclass
class MergeResult:
    kind: str                          # "up to date" | "fast-forward" | "merge" | "dry run"
    commit: str | None
    base: str | None = None
    remaps: list[Remap] = field(default_factory=list)
    conflicts: list = field(default_factory=list)       # dry run only
    rows_changed: int = 0
    worktree_updated: bool = False
    note: str = ""


def merge_into(ws: Workspace, branch: str, source: str, *, author: str, message: str | None = None,
               prefer: str | None = None, no_ff: bool = False, dry_run: bool = False,
               limit: int = DEFAULT_DIFF_ROW_LIMIT) -> MergeResult:
    with ws.repo.operation("merge", f"branch={branch}", gc_shared=True) as op:
        result = _merge(ws, branch, source, author, message, prefer, no_ff, dry_run, limit, op.id)
        op.detail = f"branch={branch} kind={result.kind} commit={result.commit}"
    return result


def _merge(ws, branch, source, author, message, prefer, no_ff, dry_run, limit, op_id) -> MergeResult:
    repo = ws.repo
    w, dsn = ws.bound_dsn(branch)
    head = repo.head(branch)
    if head is None:
        raise RepositoryError(f"branch {branch!r} has no commits yet; commit first")
    if w.base_commit != head:
        raise RepositoryError(f"the working database of {branch!r} is behind its branch; run `pgv update` first")
    if not repo.status(dsn, branch, base=head).clean:
        raise RepositoryError(f"the working database of {branch!r} has uncommitted changes; commit them first")
    theirs = repo.resolve(source)
    anc = Ancestry(repo.store)
    if anc.is_ancestor(theirs, head):
        return MergeResult("up to date", head, note=f"{branch} already contains {theirs[:12]}")
    if anc.is_ancestor(head, theirs) and not no_ff:
        if dry_run:
            return MergeResult("dry run", None, head, note=f"would fast-forward {branch} to {theirs[:12]}")
        repo.meta.publish(repo.id, theirs, decode_commit(repo.store.get(theirs, ObjectKind.COMMIT)), branch,
                          expected=head)
        return _update_worktree(ws, branch, MergeResult("fast-forward", theirs, head))
    result = merge_heads(repo, ws, branch, head, theirs, source_label=source, author=author, message=message,
                         prefer=prefer, dry_run=dry_run, limit=limit, op_id=op_id)
    if result.kind != "merge":
        return result
    return _update_worktree(ws, branch, result)


def merge_heads(repo, scratch_ws: Workspace, branch: str, head: str, theirs: str, *, source_label: str, author: str,
                message: str | None = None, prefer: str | None = None, dry_run: bool = False,
                limit: int = DEFAULT_DIFF_ROW_LIMIT, op_id: int | None = None, resolutions=None) -> MergeResult:
    """Merge commit `theirs` into `branch` (currently at `head`): plan, build and validate in a scratch
    database on `scratch_ws`'s server, capture, then publish the branch with a compare-and-swap.
    Used by `pgv merge` (then the working database is updated) and by the team server's merge
    requests (no working database, Phase 5d).  Nothing is published before the last step."""
    anc = Ancestry(repo.store)
    base = anc.merge_base(head, theirs)                  # CrissCrossError when ambiguous
    if base is None:
        raise RepositoryError(f"{branch} and {source_label} share no history; they cannot be merged")
    source = source_label

    b, o, t = commit_side(repo.store, base), commit_side(repo.store, head), commit_side(repo.store, theirs)
    merged_schema, schema_conflicts = merge_schemas(b.schema, o.schema, t.schema)
    if schema_conflicts:
        if dry_run:
            return MergeResult("dry run", None, base, conflicts=schema_conflicts)
        raise MergeConflictsError(schema_conflicts)
    plan = plan_merge(b, o, t, merged_schema, prefer=prefer, limit=limit, **({"resolutions": resolutions}
                                                                             if resolutions else {}))
    if plan.conflicts and not dry_run:
        raise MergeConflictsError(plan.conflicts)

    scratch = f"{repo.info.name[:30]}_merge_{uuid.uuid4().hex[:10]}".lower()
    # recorded BEFORE it exists, so `doctor` can find and drop it if this process dies
    if op_id is not None:
        repo.meta.set_operation_detail(op_id, f"branch={branch} scratch={scratch}")
    scratch_ws._create_database(scratch)
    scratch_dsn = make_conninfo(scratch_ws.server_dsn, dbname=scratch)
    try:
        with connect(scratch_dsn) as conn:
            if plan.conflicts:                                    # dry run with row conflicts: report them all
                return MergeResult("dry run", None, base, plan.remaps, plan.conflicts, plan.changed_rows)
            constraint_conflicts = build(plan, conn)
            if constraint_conflicts:
                if dry_run:
                    return MergeResult("dry run", None, base, plan.remaps, constraint_conflicts, plan.changed_rows)
                raise MergeConflictsError(constraint_conflicts)
            if dry_run:
                return MergeResult("dry run", None, base, plan.remaps, [], plan.changed_rows,
                                   note="no conflicts; nothing was published")
            pg_major = server_major(conn)
            snap = snapshot(conn, repo.store, merged_schema.name, o.manifest, identity_hints=plan.new_records,
                            chosen_keys=chosen_keys_of(merged_schema))
        _check_identities(plan, Side("merge", snap.manifest, snap.schema, repo.store))
        m = repo.store.put(ObjectKind.MANIFEST, encode_manifest(snap.manifest))
        msg = message or f"Merge {source} into {branch}"
        commit = Commit((head, theirs), m.hash, msg, author, datetime.now(timezone.utc), pg_major)
        c = repo.store.put(ObjectKind.COMMIT, encode_commit(commit))
        needed = {c.hash, m.hash, head, theirs} | snap.manifest.referenced_objects()
        missing = sorted(h for h in needed if not repo.store.exists(h))
        if missing:
            raise ObjectNotFoundError(f"{len(missing)} object(s) of the merge commit are not stored; nothing published")
        repo.meta.publish(repo.id, c.hash, commit, branch, expected=head)        # the branch only
    finally:
        scratch_ws._drop(scratch)
    return MergeResult("merge", c.hash, base, plan.remaps, [], plan.changed_rows)


def _check_identities(plan, captured: Side) -> None:
    """Every merged row must be captured under exactly the identity the merge decided."""
    idx = _Index(captured)
    for q, tp in plan.tables.items():
        for u, k, _ in tp.rows:
            if idx.uuid_at(q, k) != u:
                raise DataIntegrityError(f"{q}: the captured merge result does not carry the merged record "
                                         f"identity at key {k} (internal error); nothing was published")


def _update_worktree(ws: Workspace, branch: str, result: MergeResult) -> MergeResult:
    try:
        ws.reset_to(branch, result.commit)                       # resets the data, THEN moves the base
        result.worktree_updated = True
    except (PgvError, psycopg.Error) as exc:
        result.note = (f"the merge is published, but the working database could not be updated "
                       f"({type(exc).__name__}: {exc}); run `pgv update` to finish")
    return result
