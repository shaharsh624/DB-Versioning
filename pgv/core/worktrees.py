"""Working databases ("worktrees") and branches (Phase 2, decisions 19-23).

A worktree is one PostgreSQL database that belongs to one branch, plus its
BASE: the commit its content came from.

  * One database per branch (decision 20).  `checkout` switches to the
    branch's database and creates it (from the branch head) the first time; it
    never restores over an existing database, so nothing uncommitted is lost.
  * Commits from a worktree use its base as the parent and publish only if the
    branch is still there (decision 19); the base moves to the new commit in
    the same metadata transaction.  A stale worktree is refused, never merged
    silently (merging is Phase 3).
  * A worktree is bound to its server's system identifier and its database's
    OID (decision 22): a dropped and re-created database of the same name is
    not mistaken for the old one.
  * All worktrees of a repository live on one server, reached through
    `server_dsn` (any connection string to that server; the database name in
    it is replaced per worktree).  Creating databases needs CREATEDB.
  * pgv drops only databases it created itself; removing the worktree of the
    original database (the one given to `init`) only unregisters it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from pgv.core import tracking
from pgv.core.ancestry import Ancestry
from pgv.core.metadata import Worktree
from pgv.core.repository import CommitResult, Repository
from pgv.core.reset import ResetResult, reset_database
from pgv.core.restorer import load_commit
from pgv.core.status import StatusReport
from pgv.errors import RepositoryError, UnsupportedSchemaError
from pgv.postgres.connection import connect, database_identity, drop_database
from pgv.postgres.ddl import superuser_only
from pgv.postgres.schema import Schema

_BAD_BRANCH = re.compile(r"[\s\x00-\x1f\x7f]")
MAX_BRANCH = 200


def _short(h: str | None) -> str:
    return h[:12] if h else "none"


class WorktreeMismatchError(RepositoryError):
    """The database found under a worktree's name is not the registered one."""


def check_branch_name(name: str) -> str:
    if not name or len(name) > MAX_BRANCH or _BAD_BRANCH.search(name) or ".." in name:
        raise RepositoryError(f"invalid branch name {name!r}: it must be 1-{MAX_BRANCH} characters, without "
                              f"spaces, control characters or '..'")
    return name


def database_name_for(repo: str, branch: str) -> str:
    """`<repo>_<branch>`: lowercase, anything but a-z0-9 becomes '_', at most 63 bytes."""
    base = re.sub(r"[^a-z0-9]+", "_", f"{repo}_{branch}".lower()).strip("_") or "pgv"
    return base[:63]


@dataclass
class BranchInfo:
    name: str
    head: str
    worktree: Worktree | None


class Workspace:
    def __init__(self, repo: Repository, server_dsn: str) -> None:
        self.repo, self.server_dsn = repo, server_dsn

    # -- worktrees --------------------------------------------------------------------
    def worktrees(self) -> dict[str, Worktree]:
        return self.repo.meta.worktrees(self.repo.id)

    def worktree(self, branch: str) -> Worktree:
        w = self.worktrees().get(branch)
        if w is None:
            raise RepositoryError(f"branch {branch!r} has no working database; use `checkout {branch}`")
        return w

    def dsn(self, w: Worktree) -> str:
        return make_conninfo(self.server_dsn, dbname=w.database)

    def bound_dsn(self, branch: str) -> tuple[Worktree, str]:
        """The worktree and its connection string, after checking that the
        database there is really the registered one."""
        w = self.worktree(branch)
        dsn = self.dsn(w)
        try:
            with connect(dsn) as conn:
                server, name, oid = database_identity(conn)
        except psycopg.OperationalError:
            raise WorktreeMismatchError(f"the working database {w.database!r} of branch {branch!r} cannot be "
                                        f"reached (dropped?). `worktree remove {branch}` unregisters it.") from None
        if (server, name, oid) != (w.server_id, w.database, w.database_oid):
            raise WorktreeMismatchError(
                f"database {w.database!r} is not the working database registered for branch {branch!r} "
                f"(it was dropped and re-created, or this is another server). Nothing was done.")
        return w, dsn

    def adopt(self, branch: str, database_dsn: str) -> Worktree:
        """Register an existing database as the worktree of `branch`, based on
        the branch head (used to upgrade Phase 1 repositories)."""
        with connect(database_dsn) as conn:
            server, name, oid = database_identity(conn)
        w = Worktree(check_branch_name(branch), server, name, oid, self.repo.head(branch), created_by_pgv=False)
        self.repo.meta.add_worktree(self.repo.id, w)
        return w

    # -- identity tracking (decision 50) ----------------------------------------------
    def _tracking_on(self) -> bool:
        return self.repo.meta.get_repository(self.repo.info.name).tracking

    def _install_tracking(self, dsn: str, base: str) -> None:
        with connect(dsn) as conn, conn.transaction():
            tracking.install(conn, load_commit(self.repo.store, base).schema, base)

    def track_enable(self) -> list[str]:
        """Install the tracker in EVERY working database, then mark the repository, so working
        databases created later get it too.  Each database must be committed (clean): changes
        made before tracking started could not be tracked."""
        targets = []
        for branch, w in sorted(self.worktrees().items()):
            _, dsn = self.bound_dsn(branch)
            if w.base_commit is None:
                raise RepositoryError(f"the working database of {branch!r} has no commit yet; commit it first")
            if not self.repo.status(dsn, branch, base=w.base_commit).clean:
                raise RepositoryError(f"the working database of {branch!r} has uncommitted changes; commit them "
                                      f"first (changes made before tracking starts cannot be tracked)")
            targets.append((branch, dsn, w.base_commit))
        done: list[str] = []
        try:
            for branch, dsn, base in targets:
                self._install_tracking(dsn, base)
                done.append(dsn)
        except BaseException:
            for dsn in done:                          # all or nothing
                with connect(dsn) as conn, conn.transaction():
                    tracking.remove(conn, self.repo.info.schema_name)
            raise
        self.repo.meta.set_tracking(self.repo.id, True)
        return [b for b, _, _ in targets]

    def track_disable(self) -> list[str]:
        """Remove every trace of the tracker from every working database, and unmark the repository."""
        out = []
        for branch in sorted(self.worktrees()):
            _, dsn = self.bound_dsn(branch)
            with connect(dsn) as conn, conn.transaction():
                if tracking.installed(conn):
                    tracking.remove(conn, self.repo.info.schema_name)
                    out.append(branch)
        self.repo.meta.set_tracking(self.repo.id, False)
        return out

    def track_status(self) -> tuple[bool, dict[str, int | None]]:
        """(repository flag, branch -> logged changes waiting for the next commit, or None if not installed)."""
        out: dict[str, int | None] = {}
        for branch in sorted(self.worktrees()):
            _, dsn = self.bound_dsn(branch)
            with connect(dsn) as conn:
                out[branch] = (conn.execute("SELECT count(*) FROM pgv_track.changes").fetchone()[0]
                               if tracking.installed(conn) else None)
        return self._tracking_on(), out

    def status(self, branch: str) -> StatusReport:
        w, dsn = self.bound_dsn(branch)
        return self.repo.status(dsn, branch, base=w.base_commit)

    def commit(self, branch: str, message: str, author: str, **kw) -> CommitResult:
        w, dsn = self.bound_dsn(branch)
        return self.repo.commit(dsn, message, author, branch, base=w.base_commit, worktree=branch, **kw)

    def reset_to(self, branch: str, commit: str) -> ResetResult:
        """Replace the working database's content by `commit` and make it the
        base.  The caller has checked there is no uncommitted work."""
        w, dsn = self.bound_dsn(branch)
        with connect(dsn) as conn:
            result = reset_database(self.repo.store, commit, conn, chosen_keys=self.repo.chosen_keys(w.base_commit))
        self.repo.meta.set_worktree_base(self.repo.id, branch, w.base_commit, commit)
        return result

    def update(self, branch: str) -> str:
        """Fast-forward a stale working database to its branch head (decision 33)."""
        w, dsn = self.bound_dsn(branch)
        head = self.repo.head(branch)
        if head is None or head == w.base_commit:
            return f"{branch} is up to date"
        if w.base_commit is None or not Ancestry(self.repo.store).is_ancestor(w.base_commit, head):
            raise RepositoryError(f"the working database of {branch!r} is not an ancestor of the branch head "
                                  f"({_short(w.base_commit)} vs {_short(head)}): the histories diverged, which needs "
                                  f"a merge, not an update")
        if not self.repo.status(dsn, branch, base=w.base_commit).clean:
            if self.repo.status(dsn, branch, base=head).clean:
                # a previous update reloaded the data but could not record the new base: just record it
                self.repo.meta.set_worktree_base(self.repo.id, branch, w.base_commit, head)
                return f"{branch}: database already matched {_short(head)}; recorded it as the base"
            raise RepositoryError(f"the working database of {branch!r} has uncommitted changes; commit them first "
                                  f"(they would be overwritten)")
        r = self.reset_to(branch, head)
        return f"updated {branch} from {_short(w.base_commit)} to {_short(head)} ({r.mode}, {r.rows} rows)"

    def checkout(self, branch: str, *, create: bool = False, from_ref: str | None = None,
                 database: str | None = None) -> tuple[Worktree, bool]:
        """Return the worktree of `branch` (creating the branch first when
        `create`), and whether a new database was made."""
        check_branch_name(branch)
        if create:
            start = self.repo.resolve(from_ref) if from_ref else None
            if start is None:
                raise RepositoryError("a new branch needs a starting commit: pass the branch or commit to start from")
            self.repo.meta.create_branch(self.repo.id, branch, start)
        elif from_ref is not None:
            raise RepositoryError("a starting point is only used when creating a branch")
        existing = self.worktrees().get(branch)
        if existing is not None:
            if database and database != existing.database:
                raise RepositoryError(f"branch {branch!r} already works in database {existing.database!r}")
            self.bound_dsn(branch)
            return existing, False
        head = self.repo.head(branch)
        if head is None:
            raise RepositoryError(f"branch {branch!r} does not exist (or has no commits yet)")
        try:
            return self._create_worktree(branch, head, database), True
        except BaseException:
            if create:                                # all or nothing: no branch without its database
                self.repo.meta.delete_branch(self.repo.id, branch, head)
            raise

    def _create_database(self, name: str, schema: Schema | None = None) -> None:
        """An EMPTY database (template0) with the init database's encoding and locale.

        Decision 71: when `schema` needs an extension this user cannot create (one that is not "trusted"
        needs a superuser), the database is copied from template1 instead, IF a superuser installed the
        extension there at the recorded version (PostgreSQL's usual way to give every new database an
        extension).  Otherwise this refuses before creating anything, saying what to ask the superuser."""
        settings = self._template_settings()
        template = "template0"
        if schema is not None and schema.extensions:
            with psycopg.connect(self.server_dsn) as c:
                blocked = [e for e in schema.extensions.values() if superuser_only(c, e)]
            if blocked:
                with psycopg.connect(make_conninfo(self.server_dsn, dbname="template1")) as t1:
                    present = {n: (v, s) for n, v, s in t1.execute(
                        "SELECT x.extname, x.extversion, n.nspname FROM pg_extension x "
                        "JOIN pg_namespace n ON n.oid = x.extnamespace")}
                    t1_settings = t1.execute("SELECT pg_encoding_to_char(encoding), datcollate, datctype FROM "
                                             "pg_database WHERE datname = 'template1'").fetchone()
                missing = [e for e in blocked if present.get(e.name) != (e.version, e.schema)]
                if missing:
                    raise UnsupportedSchemaError(schema.name, [
                        f"extension {e.name} {e.version}: only a superuser can create it (it is not a \"trusted\" "
                        f"extension), and pgv makes this new database itself as an ordinary user. Ask a superuser "
                        f"to install it ONCE in template1, which pgv then copies new databases from: psql -d "
                        f"template1 -c \"CREATE EXTENSION {e.name} VERSION '{e.version}' SCHEMA {e.schema}\""
                        + (f" (template1 has version {present[e.name][0]} in schema {present[e.name][1]})"
                           if e.name in present else "")
                        for e in missing])
                if tuple(t1_settings) != tuple(settings):
                    raise UnsupportedSchemaError(schema.name, [
                        f"template1 holds the needed extension(s), but its encoding/locale {tuple(t1_settings)} "
                        f"differs from the repository database's {tuple(settings)}, so new databases cannot be "
                        f"copied from it"])
                template = "template1"
        with psycopg.connect(self.server_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {} ENCODING {} LC_COLLATE {} LC_CTYPE {}").format(
                sql.Identifier(name), sql.Identifier(template), *(sql.Literal(v) for v in settings)))

    def _create_worktree(self, branch: str, head: str, database: str | None) -> Worktree:
        name = database or self._free_name(database_name_for(self.repo.info.name, branch))
        self._create_database(name, load_commit(self.repo.store, head).schema)
        dsn = make_conninfo(self.server_dsn, dbname=name)
        try:
            self.repo.restore(head, dsn)
            if self._tracking_on():                   # the repository tracks identities: so does this database
                self._install_tracking(dsn, head)
            with connect(dsn) as conn:
                server, dbname, oid = database_identity(conn)
            w = Worktree(branch, server, dbname, oid, head, created_by_pgv=True)
            self.repo.meta.add_worktree(self.repo.id, w)
        except BaseException:
            self._drop(name)                          # never leave a half-made database behind
            raise
        return w

    def _template_settings(self) -> tuple[str, str, str]:
        """New databases copy the encoding and libc locale of the server
        connection's database, so text sorts and compares the same way."""
        with psycopg.connect(self.server_dsn) as c:
            # datlocprovider exists from PostgreSQL 15; older servers only have libc ('c')
            row = c.execute("SELECT pg_encoding_to_char(d.encoding), d.datcollate, d.datctype, "
                            "coalesce(to_jsonb(d) ->> 'datlocprovider', 'c') "
                            "FROM pg_database d WHERE d.datname = current_database()").fetchone()
        encoding, collate, ctype, provider = row
        if provider != "c":
            raise UnsupportedSchemaError("server", [
                f"the database uses the {'ICU' if provider == 'i' else provider!r} locale provider; creating working "
                f"databases with the same locale is only supported for the libc provider yet"])
        return encoding, collate, ctype

    def _free_name(self, wanted: str) -> str:
        with psycopg.connect(self.server_dsn) as c:
            taken = {r[0] for r in c.execute("SELECT datname FROM pg_database")}
        if wanted not in taken:
            return wanted
        for i in range(2, 1000):
            candidate = f"{wanted[:63 - len(str(i)) - 1]}_{i}"
            if candidate not in taken:
                return candidate
        raise RepositoryError(f"no free database name like {wanted!r}")

    def _drop(self, name: str) -> None:
        drop_database(self.server_dsn, name)

    def remove(self, branch: str, *, force: bool = False, current: str | None = None) -> str:
        """Remove `branch`'s worktree.  Returns what was done."""
        if branch == current:
            raise RepositoryError(f"{branch!r} is this folder's current working database; check out another "
                                  f"branch first")
        w = self.worktree(branch)
        reachable = True
        try:
            self.bound_dsn(branch)
        except WorktreeMismatchError:
            reachable = False                         # gone or replaced: nothing of ours to drop
        if reachable and not force and not self.status(branch).clean:
            raise RepositoryError(f"the working database of {branch!r} has uncommitted changes; commit them or "
                                  f"pass force")
        if reachable and w.created_by_pgv:
            self._drop(w.database)
            done = f"dropped database {w.database!r}"
        else:
            done = f"unregistered database {w.database!r} (pgv did not create it, so it was kept)" \
                if reachable else f"unregistered missing database {w.database!r}"
        self.repo.meta.remove_worktree(self.repo.id, branch)
        return done

    # -- branches ---------------------------------------------------------------------
    def branches(self) -> list[BranchInfo]:
        wts = self.worktrees()
        return [BranchInfo(n, h, wts.get(n)) for n, h in self.repo.meta.branches(self.repo.id).items()]

    def create_branch(self, name: str, from_ref: str) -> str:
        start = self.repo.resolve(from_ref)
        self.repo.meta.create_branch(self.repo.id, check_branch_name(name), start)
        return start

    def delete_branch(self, name: str, *, force: bool = False) -> None:
        head = self.repo.head(name)
        if head is None:
            raise RepositoryError(f"no branch named {name!r}")
        if name in self.worktrees():
            raise RepositoryError(f"branch {name!r} still has a working database; remove it first")
        if not force:
            others = [h for n, h in self.repo.meta.branches(self.repo.id).items() if n != name]
            reachable = set()
            for h in others:
                reachable.update(c for c, _ in self.repo.log(h))
            if head not in reachable:
                raise RepositoryError(f"branch {name!r} has commits no other branch contains; deleting it would "
                                      f"make them unreachable (pass force to delete anyway; the objects stay)")
        self.repo.meta.delete_branch(self.repo.id, name, head)
