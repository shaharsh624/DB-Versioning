"""`pgv doctor`: find what crashes and interruptions leave behind (decision 39).

Reports, and with repair=True fixes ONLY what is safe to fix:

  abandoned operation    journal says "running" but no process holds its operation
                         lock any more (advisory locks die with the session)   -> marked failed
  leftover scratch db    a merge recorded its scratch database name in the journal before creating
                         it; the merge is no longer running and the database still exists  -> dropped
  temporary file         ".tmp-*" in the object store older than the grace period    -> deleted
  broken worktree        its database is gone or was re-created                       report only
  stale worktree         its branch is ahead of it (e.g. a merge whose update failed) report only
  damaged object         a reachable commit fails offline verification               report only

It never changes user data and never deletes objects (that is `gc`'s job).
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import timedelta

import psycopg

from pgv.core.gc import DEFAULT_GRACE
from pgv.core.manifest import decode_commit
from pgv.core.repository import Repository
from pgv.core.verify import verify_commit
from pgv.core.worktrees import Workspace, WorktreeMismatchError
from pgv.errors import ManifestFormatError, ObjectCorruptError, ObjectNotFoundError
from pgv.storage.object_store import ObjectKind

_SCRATCH = re.compile(r"\bscratch=(\S+)")


@dataclass
class Finding:
    kind: str
    detail: str
    repaired: bool = False

    def __str__(self) -> str:
        return f"{'[repaired] ' if self.repaired else ''}{self.kind}: {self.detail}"


@dataclass
class DoctorReport:
    findings: list[Finding] = field(default_factory=list)

    @property
    def unresolved(self) -> list[Finding]:
        return [f for f in self.findings if not f.repaired]

    @property
    def damaged(self) -> bool:
        return any(f.kind == "damaged object" for f in self.unresolved)


def doctor(repo: Repository, ws: Workspace | None, *, repair: bool = False, grace: timedelta = DEFAULT_GRACE,
           check_objects: bool = True) -> DoctorReport:
    report = DoctorReport()
    meta = repo.meta

    # -- journal -----------------------------------------------------------------------------
    for op in meta.operations(repo.id):
        alive = op.status == "running" and meta.operation_alive(op.id)
        if op.status == "running" and not alive:
            f = Finding("abandoned operation", f"{op.kind} #{op.id} started {op.started_at:%Y-%m-%d %H:%M} UTC "
                                               f"is still marked running, but its process is gone")
            if repair:
                f.repaired = meta.mark_abandoned(op.id)
            report.findings.append(f)
        m = _SCRATCH.search(op.detail or "")
        if m and not alive and ws is not None and _database_exists(ws.server_dsn, m.group(1)):
            f = Finding("leftover scratch database", f"{m.group(1)} (from {op.kind} #{op.id})")
            if repair:
                ws._drop(m.group(1))
                f.repaired = True
            report.findings.append(f)

    # -- object store temporary files ------------------------------------------------------------
    cutoff = time.time() - grace.total_seconds()
    for p in getattr(repo.store, "temp_files", lambda: [])():
        if p.stat().st_mtime < cutoff:
            f = Finding("temporary file", f"{p.name} (an interrupted object write)")
            if repair:
                p.unlink(missing_ok=True)
                f.repaired = True
            report.findings.append(f)

    # -- working databases ------------------------------------------------------------------------
    if ws is not None:
        branches = meta.branches(repo.id)
        for branch, w in meta.worktrees(repo.id).items():
            try:
                ws.bound_dsn(branch)
            except WorktreeMismatchError as exc:
                report.findings.append(Finding("broken worktree", str(exc)))
                continue
            if branches.get(branch) != w.base_commit:
                report.findings.append(Finding("stale worktree", f"branch {branch} is ahead of its working database "
                                                                 f"{w.database}; run `pgv update` there"))

    # -- objects of every reachable commit --------------------------------------------------------
    if check_objects:
        checked: set = set()                      # each chunk is checked ONCE across the history (decision 53)
        for c in sorted(_walk(repo, report)):
            r = verify_commit(repo.store, c, checked=checked)
            for problem in r.problems:
                report.findings.append(Finding("damaged object", f"commit {c[:12]}: {problem}"))
    return report


def _walk(repo: Repository, report: DoctorReport) -> set[str]:
    """Reachable commits, like gc.reachable_commits, but a commit object that
    cannot be read is REPORTED (and its ancestors skipped) instead of stopping
    the whole check: doctor must survive the damage it is looking for."""
    roots = set(repo.meta.branches(repo.id).values()) | set(repo.meta.remote_refs(repo.id).values())
    roots |= {w.base_commit for w in repo.meta.worktrees(repo.id).values() if w.base_commit}
    seen: set[str] = set()
    todo = sorted(roots)
    while todo:
        c = todo.pop()
        if c in seen:
            continue
        seen.add(c)
        try:
            todo.extend(decode_commit(repo.store.get(c, ObjectKind.COMMIT)).parents)
        except (ObjectNotFoundError, ObjectCorruptError, ManifestFormatError) as exc:
            report.findings.append(Finding("damaged object", f"commit {c[:12]} cannot be read "
                                                             f"({type(exc).__name__}); its history is not checked"))
    return seen


def _database_exists(server_dsn: str, name: str) -> bool:
    with psycopg.connect(server_dsn) as c:
        return c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone() is not None
