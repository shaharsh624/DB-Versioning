"""A pgv repository: the object store + its rows in the metadata database.

The commit protocol (docs/PHASE1_SPEC.md), and why each step is safe:

  1. capture the database in one consistent read (snapshotter); this writes
     chunk and schema objects.  A crash here leaves only unreferenced objects.
  2. write the manifest and commit objects.  Still invisible: no branch
     points at them.
  3. check that EVERY object the commit refers to is in the store.
  4. publish: one metadata transaction inserts the commit and moves the branch
     by compare-and-swap.  This is the only step that makes anything visible,
     and it is all-or-nothing.  If another writer moved the branch first:
     BranchMovedError, nothing published, and a retry captures again on top of
     the new head.

So "a branch never points to an incomplete commit": objects are durable
before the pointer moves, and the pointer moves atomically or not at all.
Failures can leave orphan objects behind (harmless; garbage collection is
Phase 4).

Core logic only: no printing, no CLI.  Logging carries ids and counts only.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID

import psycopg

from pgv.core import tracking
from pgv.core.manifest import Commit, decode_commit, encode_commit, encode_manifest, same_state
from pgv.core.metadata import MetadataStore, RepositoryInfo, Worktree
from pgv.core.restorer import RestoreResult, load_commit, restore
from pgv.core.snapshotter import DEFAULT_MAX_CHUNK_BYTES, SnapshotResult, TableStats, snapshot
from pgv.core.status import StatusReport, status as compute_status
from pgv.core.verify import VerifyReport, verify_commit
from pgv.errors import BranchMovedError, NothingToCommitError, ObjectNotFoundError, PgvError, RepositoryError
from pgv.postgres.connection import connect, consistent_read, database_identity, server_major
from pgv.postgres.schema import capture_schema, chosen_keys_of
from pgv.storage.object_store import ObjectKind, ObjectStore, is_object_hash

log = logging.getLogger("pgv")
_ID_PREFIX = re.compile(r"[0-9a-fA-F]{7,64}")          # a commit id, or the start of one

HEAD = object()          # "the branch's current head", as opposed to an explicit base commit


class _Op:
    """A running journal entry: its id, and the detail to record when it is done."""

    def __init__(self, op_id: int) -> None:
        self.id, self.detail, self.finished = op_id, None, False


@dataclass
class CommitResult:
    commit: str
    parent: str | None
    branch: str
    warnings: list[str] = field(default_factory=list)
    tables: dict[str, TableStats] = field(default_factory=dict)
    objects_written: int = 0
    bytes_written: int = 0


def safe_error(exc: BaseException) -> str:
    """What the journal may record about a failure: the error CLASS (plus the
    SQLSTATE code for database errors).  Never the message: PostgreSQL messages
    can quote row values ("Key (email)=(ann@x) already exists")."""
    name = type(exc).__name__
    sqlstate = getattr(exc, "sqlstate", None)
    return f"{name} [{sqlstate}]" if sqlstate else name


class Repository:
    def __init__(self, meta: MetadataStore, store: ObjectStore, info: RepositoryInfo) -> None:
        self.meta, self.store, self.info = meta, store, info

    # -- creation ----------------------------------------------------------------
    @classmethod
    def init(cls, meta: MetadataStore, store: ObjectStore, name: str, source_dsn: str,
             schema: str = "public", store_uri: str = "") -> tuple["Repository", list[str]]:
        """Create a repository for `schema` of the database at `source_dsn`.
        The database is inspected FIRST: if it cannot be versioned, the error
        lists every problem and no repository is created."""
        meta.migrate()
        with connect(source_dsn) as conn:
            server_id, database, oid = database_identity(conn)
            with consistent_read(conn):
                warnings = capture_schema(conn, schema).warnings     # raises UnsupportedSchemaError
        # The database itself becomes the first working database, on branch main (Phase 2).
        first = Worktree("main", server_id, database, oid, None, created_by_pgv=False)
        info = meta.create_repository(name, store_uri, schema, worktree=first)
        log.info("repository %s created (id %s)", name, info.id)
        return cls(meta, store, info), warnings

    @classmethod
    def open(cls, meta: MetadataStore, store: ObjectStore, name: str) -> "Repository":
        return cls(meta, store, meta.get_repository(name))

    @property
    def id(self) -> UUID:
        return self.info.id

    # -- refs ----------------------------------------------------------------------
    def head(self, branch: str = "main") -> str | None:
        return self.meta.branch_head(self.id, branch)

    def resolve(self, ref: str) -> str:
        """A branch name, a remote-tracking name (origin/main), a full commit id, or the start of one
        (at least 7 characters, like the 12 pgv prints) that only one commit of this repository has
        -> commit id.  A branch wins over a commit id prefix of the same spelling, as in Git."""
        head = self.meta.branch_head(self.id, ref)
        if head is not None:
            return head
        tracked = self.meta.remote_refs(self.id).get(ref)           # "origin/main" (decision 51)
        if tracked is not None:
            return tracked
        if is_object_hash(ref) and self.store.exists(ref):
            return ref
        if _ID_PREFIX.fullmatch(ref):                               # trial note T17
            found = self.meta.commits_with_prefix(self.id, ref.lower())
            if len(found) > 1:
                many = len(found) > 10                              # at most 11 are fetched
                shown = ", ".join(h[:16] for h in found[:10]) + (", ..." if many else "")
                count = "more than 10" if many else str(len(found))
                raise RepositoryError(f"commit id {ref!r} is ambiguous: {count} commits start with it ({shown});"
                                      f" give more characters")
            if len(found) == 1 and self.store.exists(found[0]):
                return found[0]
        raise RepositoryError(f"{ref!r} is neither a branch of repository {self.info.name!r} nor a stored commit"
                              f" (a commit can be named by its id or the first 7 or more characters of it)")

    # -- chosen keys (decision 55) ----------------------------------------------------
    def chosen_keys(self, base: str | None) -> dict[str, tuple[str, tuple[str, ...]]]:
        """Keys chosen for tables without a primary key: those recorded in `base`'s schema, updated
        by choices made since (`pgv key set`)."""
        out = chosen_keys_of(load_commit(self.store, base).schema) if base else {}
        out.update(self.meta.chosen_keys(self.id))
        return out

    def choose_key(self, source_dsn: str, table: str, constraint: str) -> tuple[str, ...]:
        """Identify `table` (which has no primary key) by its UNIQUE constraint `constraint`, whose
        columns must all be NOT NULL.  Takes effect at the next commit."""
        from pgv.postgres.schema import unique_key_candidates
        with connect(source_dsn) as conn:
            row = conn.execute("SELECT c.oid, EXISTS (SELECT 1 FROM pg_constraint p WHERE p.conrelid = c.oid "
                               "AND p.contype = 'p') FROM pg_class c WHERE c.relnamespace = %s::regnamespace "
                               "AND c.relname = %s AND c.relkind = 'r'", (self.info.schema_name, table)).fetchone()
            if row is None:
                raise RepositoryError(f"no table {table!r} in schema {self.info.schema_name!r}")
            if row[1]:
                raise RepositoryError(f"table {table!r} has a primary key, which already identifies its rows")
            found = unique_key_candidates(conn, row[0]).get(constraint)
        if found is None:
            raise RepositoryError(f"table {table!r} has no UNIQUE constraint named {constraint!r}")
        cols, not_null = found
        if not not_null:
            raise RepositoryError(f"constraint {constraint!r} has a column that allows NULL; rows with NULL there "
                                  f"cannot be told apart (make the columns NOT NULL first)")
        self.meta.set_chosen_key(self.id, table, constraint, cols)
        return cols

    # -- commit --------------------------------------------------------------------
    def commit(self, source_dsn: str, message: str, author: str, branch: str = "main", *,
               base: str | None | object = HEAD, worktree: str | None = None,
               allow_empty: bool = False, max_chunk_bytes: int = DEFAULT_MAX_CHUNK_BYTES,
               progress: Callable[[str, int], None] | None = None, timeout: str | None = None,
               _before_publish: Callable[[], None] | None = None) -> CommitResult:
        """Commit the database at `source_dsn` onto `branch`.

        `base` is the commit the database's content came from (decision 19).
        It becomes the parent, and the commit is published only if `branch` is
        still at `base`.  Working databases always pass it (see worktrees.py).
        The default, HEAD, means "whatever the branch points at now": correct
        only when ONE database ever feeds the branch (Phase 1 usage)."""
        if not message.strip():
            raise RepositoryError("a commit message is required")
        with self.operation("commit", f"branch={branch}", gc_shared=True) as op:
            result = self._commit(source_dsn, message, author, branch, base, worktree, allow_empty,
                                  max_chunk_bytes, _before_publish, progress, timeout)
            op.detail = f"branch={branch} commit={result.commit} objects_written={result.objects_written}"
        log.info("commit %s on %s (%d objects, %d bytes written)", result.commit[:12], branch,
                 result.objects_written, result.bytes_written)
        return result

    def _commit(self, source_dsn, message, author, branch, base, worktree, allow_empty, max_chunk_bytes,
                before_publish, progress=None, timeout=None):
        head = self.head(branch)
        if base is not HEAD and base != head:
            raise BranchMovedError(
                f"branch {branch!r} is at {head[:12] if head else 'nothing'}, but this database's content comes from "
                f"{base[:12] if base else 'nothing'}: committing it would undo the newer commits. Nothing was "
                f"published. Bringing a database up to date needs a merge (Phase 3); for now check out the "
                f"branch into a new database.")
        head = head if base is HEAD else base          # from here on: the parent
        parent_manifest = load_commit(self.store, head).manifest if head else None
        with connect(source_dsn) as conn:
            pg_major = server_major(conn)
            snap: SnapshotResult = snapshot(conn, self.store, self.info.schema_name, parent_manifest,
                                            max_chunk_bytes=max_chunk_bytes, progress=progress, timeout=timeout,
                                            parent_commit=head, chosen_keys=self.chosen_keys(head))
        manifest_blob = encode_manifest(snap.manifest)
        if parent_manifest is not None and same_state(snap.manifest, parent_manifest) and not allow_empty:
            raise NothingToCommitError(f"nothing to commit: the database is identical to {branch} ({head[:12]})")
        m = self.store.put(ObjectKind.MANIFEST, manifest_blob)
        commit = Commit((head,) if head else (), m.hash, message, author, datetime.now(timezone.utc), pg_major)
        c = self.store.put(ObjectKind.COMMIT, encode_commit(commit))
        needed = {c.hash, m.hash, *commit.parents} | snap.manifest.referenced_objects()
        missing = sorted(h for h in needed if not self.store.exists(h))
        if missing:
            raise ObjectNotFoundError(f"{len(missing)} object(s) needed by the new commit are not in the store "
                                      f"(first: {missing[0]}); nothing was published")
        if before_publish is not None:
            before_publish()                       # test hook: simulate a crash or a racing writer here
        self.meta.publish(self.id, c.hash, commit, branch, expected=head, worktree=worktree)
        if snap.track_log is not None:                 # published: the log restarts from this commit
            try:
                with connect(source_dsn) as conn:
                    tracking.consume(conn, snap.track_log, c.hash, snap.schema)
            except (psycopg.Error, PgvError) as exc:
                snap.warnings.append(f"the commit is published, but the identity-tracking log could not be "
                                     f"cleared ({type(exc).__name__}); the next commit will compare identities")
        return CommitResult(c.hash, head, branch, snap.warnings, snap.tables,
                            snap.objects_written + int(m.created) + int(c.created),
                            snap.bytes_written + m.stored_bytes + c.stored_bytes)

    @contextmanager
    def operation(self, kind: str, detail: str, *, gc_shared: bool = False) -> Iterator["_Op"]:
        """Journal an operation and hold its locks while it runs (Phase 4a).

        The journal entry is finished (done/failed) while the locks are still
        held, so `doctor` never sees a live operation without its lock."""
        op = _Op(self.meta.start_operation(self.id, kind, detail))
        try:
            with self.meta.operation_locks(op.id, gc_shared=gc_shared):
                try:
                    yield op
                except NothingToCommitError:
                    op.finished = True
                    self._finish(op.id, "done", "nothing to commit")
                    raise
                except BaseException as exc:
                    op.finished = True
                    self._finish(op.id, "failed", error=safe_error(exc))
                    raise
                op.finished = True
                self._finish(op.id, "done", op.detail)
        except BaseException as exc:            # could not even take the locks: still journal it
            if not op.finished:
                self._finish(op.id, "failed", error=safe_error(exc))
            raise

    def _finish(self, op: int, status: str, detail: str | None = None, error: str | None = None) -> None:
        try:
            self.meta.finish_operation(op, status, detail, error)
        except psycopg.Error as exc:               # never hide the real outcome behind a journal failure
            log.warning("could not record operation %s as %s: %s", op, status, safe_error(exc))

    # -- reading -------------------------------------------------------------------
    def log(self, ref: str = "main") -> list[tuple[str, Commit]]:
        """History reachable from `ref`, newest first, read from the commit
        OBJECTS (the source of truth), not from the metadata index."""
        seen: dict[str, Commit] = {}
        todo = [self.resolve(ref)]
        while todo:
            h = todo.pop()
            if h in seen:
                continue
            seen[h] = decode_commit(self.store.get(h, ObjectKind.COMMIT))
            todo.extend(seen[h].parents)
        return sorted(seen.items(), key=lambda kv: kv[1].time, reverse=True)

    def restore(self, ref: str, target_dsn: str) -> RestoreResult:
        commit = self.resolve(ref)
        with self.operation("restore", f"commit={commit}") as op:
            with connect(target_dsn) as conn:
                result = restore(self.store, commit, conn)
            op.detail = f"commit={commit} tables={result.tables} rows={result.rows}"
        log.info("restored %s (%d tables, %d rows)", commit[:12], result.tables, result.rows)
        return result

    def status(self, source_dsn: str, branch: str = "main", base: str | None | object = HEAD) -> StatusReport:
        """What a commit to `branch` would change right now (writes nothing),
        compared with `base` (default: the branch head)."""
        head = self.head(branch) if base is HEAD else base
        parent = load_commit(self.store, head).manifest if head else None
        with connect(source_dsn) as conn:
            return compute_status(conn, self.store, self.info.schema_name, head, parent,
                                  chosen_keys=self.chosen_keys(head))

    def verify(self, ref: str) -> VerifyReport:
        return verify_commit(self.store, self.resolve(ref))
