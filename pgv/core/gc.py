"""Garbage collection by reachability (decision 38).

Failed commits and merges, `branch -d --force` and removed working databases
leave objects that nothing can reach any more.  GC deletes them.

  MARK   every commit reachable from a branch head or a worktree base (walking
         parents through the commit objects), and every object those commits
         use: the commit itself, its manifest, schema and chunks.
  SWEEP  every stored object that is not marked AND has not been used for the
         grace period (default 24 hours; reusing an object refreshes its time).

Why a lock as well: a commit writes its objects BEFORE it publishes, so they
look unreachable until the very end.  Commits and merges hold the GC lock in
SHARED mode while they run; GC takes it EXCLUSIVE for mark + sweep, so the two
never overlap.  The commit protocol's "every object must exist before
publishing" check remains a third line of defence.

Deleting is permanent.  By default GC only REPORTS (apply=False).  A commit no
branch reaches (e.g. after `branch -d --force`) is gone after an applied GC.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import timedelta

from pgv.core.ancestry import Ancestry
from pgv.core.manifest import decode_commit, decode_manifest
from pgv.core.repository import Repository
from pgv.errors import ObjectCorruptError, ObjectNotFoundError
from pgv.storage.object_store import ObjectKind

DEFAULT_GRACE = timedelta(hours=24)


@dataclass
class GcReport:
    applied: bool
    reachable_commits: int = 0
    reachable_objects: int = 0
    missing_objects: list[str] = field(default_factory=list)       # reachable but not stored: see `doctor`
    unreachable_objects: int = 0
    unreachable_bytes: int = 0
    kept_recent: int = 0                                             # unreachable but used within the grace period
    deleted_objects: int = 0
    deleted_bytes: int = 0
    unreachable_commits: list[str] = field(default_factory=list)    # from the metadata index


def collect_garbage(repo: Repository, *, apply: bool = False, grace: timedelta = DEFAULT_GRACE,
                    wait: str = "10s", now: float | None = None) -> GcReport:
    store = repo.store
    if not hasattr(store, "iter_objects") or not hasattr(store, "delete"):
        raise TypeError("this object store does not support garbage collection")
    report = GcReport(applied=apply)
    with repo.meta.gc_exclusive(wait):
        marked = _mark(repo, report)
        cutoff = (now if now is not None else time.time()) - grace.total_seconds()
        for h, size, mtime in list(store.iter_objects()):
            if h in marked:
                continue
            report.unreachable_objects += 1
            report.unreachable_bytes += size
            if mtime > cutoff:
                report.kept_recent += 1
                continue
            if apply:
                store.delete(h)
                report.deleted_objects += 1
                report.deleted_bytes += size
    report.unreachable_commits = sorted(repo.meta.commit_ids(repo.id) - marked)
    return report


def reachable_commits(repo: Repository) -> set[str]:
    roots = set(repo.meta.branches(repo.id).values()) | set(repo.meta.remote_refs(repo.id).values())
    roots |= {w.base_commit for w in repo.meta.worktrees(repo.id).values() if w.base_commit}
    anc = Ancestry(repo.store)
    out: set[str] = set()
    for r in roots:
        out |= anc.ancestors(r)
    return out


def _mark(repo: Repository, report: GcReport) -> set[str]:
    store = repo.store
    commits = reachable_commits(repo)
    report.reachable_commits = len(commits)
    marked: set[str] = set(commits)
    for c in commits:
        manifest_hash = decode_commit(store.get(c, ObjectKind.COMMIT)).manifest
        marked.add(manifest_hash)
        try:
            manifest = decode_manifest(store.get(manifest_hash, ObjectKind.MANIFEST))
        except (ObjectNotFoundError, ObjectCorruptError):
            report.missing_objects.append(manifest_hash)
            continue
        marked |= manifest.referenced_objects()
    report.reachable_objects = len(marked)
    report.missing_objects += sorted(h for h in marked if not store.exists(h) and h not in report.missing_objects)
    return marked
