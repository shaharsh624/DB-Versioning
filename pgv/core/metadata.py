"""The metadata database (schema pgv_meta): repositories, commit index,
branch pointers and an operations journal.

What lives where:
  * The COMMIT OBJECTS in the object store are the source of truth for
    history (each names its parents).  The `commits` / `commit_parents` tables
    are an index of them, so `log` and ancestry queries do not have to open
    every object.  A commit can be restored with no metadata database at all.
  * Branch pointers live ONLY here.  Moving one is the moment a commit becomes
    visible ("published").

Safety mechanisms used (all plain PostgreSQL):
  * Migrations run inside one transaction holding an ADVISORY LOCK, a named
    lock that PostgreSQL holds for us until the transaction ends, so two pgv
    processes starting at once cannot both try to create the tables.
  * `commits` and `commit_parents` are append-only: triggers refuse UPDATE,
    DELETE and TRUNCATE, so history cannot be rewritten by accident.
  * A branch moves by COMPARE-AND-SWAP: "UPDATE refs SET commit = new WHERE
    commit = the one I started from".  If another writer moved it first, the
    UPDATE matches no row, the whole transaction (including the new commit
    row) is rolled back, and BranchMovedError is raised.  Nothing is published.
  * The operations journal records every attempt as running/done/failed.  It
    stores only ids, counts and error CLASS names: never row data, never
    connection strings.

The metadata database should be separate from the databases being versioned
(plan 4.6), so its lifecycle and backups are independent of theirs.
"""
from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import psycopg
from psycopg.conninfo import conninfo_to_dict

from pgv.core.manifest import Commit
from pgv.errors import BranchMovedError, RepositoryError

MIGRATION_LOCK = 0x7067_7601          # arbitrary constant: "pgv" + 1
GC_LOCK = 0x7067_7602                 # shared: commits/merges writing objects; exclusive: gc sweeping
OP_LOCK_BASE = 1 << 40                # + operation id: held while that operation's process is alive

_V1 = r"""
CREATE SCHEMA IF NOT EXISTS pgv_meta;

CREATE TABLE pgv_meta.repositories (
    id          uuid PRIMARY KEY,
    name        text NOT NULL UNIQUE CHECK (name <> ''),
    store_uri   text NOT NULL,
    schema_name text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE pgv_meta.commits (
    repository_id uuid NOT NULL REFERENCES pgv_meta.repositories (id),
    commit_id     text NOT NULL CHECK (commit_id ~ '^[0-9a-f]{64}$'),
    manifest_id   text NOT NULL CHECK (manifest_id ~ '^[0-9a-f]{64}$'),
    message       text NOT NULL,
    author        text NOT NULL,
    committed_at  timestamptz NOT NULL,
    pg_major      int NOT NULL,
    recorded_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repository_id, commit_id)
);

CREATE TABLE pgv_meta.commit_parents (
    repository_id uuid NOT NULL,
    commit_id     text NOT NULL,
    position      smallint NOT NULL CHECK (position IN (0, 1)),
    parent_id     text NOT NULL,
    PRIMARY KEY (repository_id, commit_id, position),
    UNIQUE (repository_id, commit_id, parent_id),
    FOREIGN KEY (repository_id, commit_id) REFERENCES pgv_meta.commits,
    FOREIGN KEY (repository_id, parent_id) REFERENCES pgv_meta.commits
);

CREATE TABLE pgv_meta.refs (
    repository_id uuid NOT NULL REFERENCES pgv_meta.repositories (id),
    kind          text NOT NULL CHECK (kind IN ('branch', 'tag')),
    name          text NOT NULL CHECK (name <> ''),
    commit_id     text NOT NULL,
    version       bigint NOT NULL DEFAULT 1,
    updated_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repository_id, kind, name),
    FOREIGN KEY (repository_id, commit_id) REFERENCES pgv_meta.commits
);

CREATE TABLE pgv_meta.operations (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    repository_id uuid REFERENCES pgv_meta.repositories (id),
    kind          text NOT NULL,
    status        text NOT NULL CHECK (status IN ('running', 'done', 'failed')),
    started_at    timestamptz NOT NULL DEFAULT now(),
    finished_at   timestamptz,
    detail        text,
    error         text
);

CREATE FUNCTION pgv_meta.refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'pgv_meta.% is append-only (% refused)', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'restrict_violation';
END $$;

CREATE TRIGGER commits_append_only BEFORE UPDATE OR DELETE ON pgv_meta.commits
    FOR EACH ROW EXECUTE FUNCTION pgv_meta.refuse_change();
CREATE TRIGGER commits_no_truncate BEFORE TRUNCATE ON pgv_meta.commits
    FOR EACH STATEMENT EXECUTE FUNCTION pgv_meta.refuse_change();
CREATE TRIGGER commit_parents_append_only BEFORE UPDATE OR DELETE ON pgv_meta.commit_parents
    FOR EACH ROW EXECUTE FUNCTION pgv_meta.refuse_change();
CREATE TRIGGER commit_parents_no_truncate BEFORE TRUNCATE ON pgv_meta.commit_parents
    FOR EACH STATEMENT EXECUTE FUNCTION pgv_meta.refuse_change();
"""

_V2 = r"""
-- Phase 2: working databases ("worktrees"), one per branch (decision 20).
CREATE TABLE pgv_meta.worktrees (
    repository_id  uuid NOT NULL REFERENCES pgv_meta.repositories (id),
    branch         text NOT NULL CHECK (branch <> ''),
    server_id      text NOT NULL,         -- which PostgreSQL server (its system identifier)
    database       text NOT NULL,
    database_oid   bigint NOT NULL,       -- a re-created database gets a new OID (decision 22)
    base_commit    text,                  -- the commit this database's content came from (decision 19)
    created_by_pgv boolean NOT NULL,      -- only databases pgv created are ever dropped by pgv
    created_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repository_id, branch),
    UNIQUE (repository_id, server_id, database_oid),
    FOREIGN KEY (repository_id, base_commit) REFERENCES pgv_meta.commits
);
"""

_V3 = r"""
-- Phase 4d: opt-in identity tracking (decision 50). When on, every working database pgv
-- creates gets the tracker installed.
ALTER TABLE pgv_meta.repositories ADD COLUMN tracking boolean NOT NULL DEFAULT false;
"""

_V4 = r"""
-- Phase 4e: remote repositories (decision 51). A remote is an object store plus a metadata
-- database; its connection string is stored WITHOUT a password (environment or pgpass only).
CREATE TABLE pgv_meta.remotes (
    repository_id  uuid NOT NULL REFERENCES pgv_meta.repositories (id),
    name           text NOT NULL CHECK (name ~ '^[A-Za-z0-9_.-]+$'),
    store_uri      text NOT NULL,
    metadata_dsn   text NOT NULL,
    remote_repo    text NOT NULL,          -- the repository's name in the remote metadata database
    PRIMARY KEY (repository_id, name)
);
-- remote-tracking names ("origin/main"): read-only copies of the remote's branches
ALTER TABLE pgv_meta.refs DROP CONSTRAINT refs_kind_check;
ALTER TABLE pgv_meta.refs ADD CONSTRAINT refs_kind_check CHECK (kind IN ('branch', 'tag', 'remote'));
"""

_V5 = r"""
-- Phase 4f: encrypted remotes (decision 54). The remote repository keeps only a KEY CHECK VALUE
-- (never the key); a local remote entry remembers that it must be encrypted.
ALTER TABLE pgv_meta.repositories ADD COLUMN encryption_check text;
ALTER TABLE pgv_meta.remotes ADD COLUMN encrypted boolean NOT NULL DEFAULT false;
"""

_V6 = r"""
-- Phase 4f: tables without a primary key, identified by a UNIQUE constraint the user chose
-- (decision 55). Each commit also records the choice in its schema object.
CREATE TABLE pgv_meta.chosen_keys (
    repository_id  uuid NOT NULL REFERENCES pgv_meta.repositories (id),
    table_name     text NOT NULL,
    constraint_name text NOT NULL,
    columns        text[] NOT NULL,
    PRIMARY KEY (repository_id, table_name)
);
"""

_V7 = r"""
-- Phase 5a: the team server (decisions 59, 60). Secrets are never stored: passwords as Argon2id
-- hashes, tokens and sessions as SHA-256 of a random secret. The audit log never holds row values.
CREATE TABLE pgv_meta.users (
    id            bigserial PRIMARY KEY,
    username      text NOT NULL UNIQUE CHECK (username ~ '^[A-Za-z0-9_.-]{1,64}$'),
    password_hash text NOT NULL,
    is_admin      boolean NOT NULL DEFAULT false,
    disabled      boolean NOT NULL DEFAULT false,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE pgv_meta.tokens (
    id           bigserial PRIMARY KEY,
    user_id      bigint NOT NULL REFERENCES pgv_meta.users (id),
    name         text NOT NULL CHECK (name <> ''),
    secret_hash  text NOT NULL UNIQUE,
    prefix       text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz,
    last_used_at timestamptz,
    revoked      boolean NOT NULL DEFAULT false
);
CREATE TABLE pgv_meta.sessions (
    secret_hash  text PRIMARY KEY,
    user_id      bigint NOT NULL REFERENCES pgv_meta.users (id),
    csrf         text NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL
);
CREATE TABLE pgv_meta.permissions (
    user_id       bigint NOT NULL REFERENCES pgv_meta.users (id),
    repository_id uuid NOT NULL REFERENCES pgv_meta.repositories (id),
    role          text NOT NULL CHECK (role IN ('read', 'write', 'admin')),
    view_data     boolean NOT NULL DEFAULT false,
    PRIMARY KEY (user_id, repository_id)
);
CREATE TABLE pgv_meta.audit (
    id          bigserial PRIMARY KEY,
    at          timestamptz NOT NULL DEFAULT now(),
    user_id     bigint,
    username    text,
    action      text NOT NULL,
    target      text,
    outcome     text NOT NULL CHECK (outcome IN ('ok', 'denied', 'failed')),
    remote_addr text
);
CREATE INDEX audit_login_failures ON pgv_meta.audit (username, at) WHERE action = 'login' AND outcome <> 'ok';
CREATE TABLE pgv_meta.server_settings (
    name  text PRIMARY KEY,
    value text NOT NULL
);
"""

_V8 = r"""
-- Phase 5b/5d: branch protection on the team server (decision 65). Opt-in per branch.
CREATE TABLE pgv_meta.branch_protection (
    repository_id      uuid NOT NULL REFERENCES pgv_meta.repositories (id),
    branch             text NOT NULL,
    required_approvals int NOT NULL DEFAULT 0 CHECK (required_approvals BETWEEN 0 AND 10),
    PRIMARY KEY (repository_id, branch)
);
"""

_V9 = r"""
-- Phase 5d: merge requests (decision 65). A preview stores only each conflict's kind, table, record
-- identity and columns: never values or keys (they can be data); details are recomputed for readers
-- allowed to see data.
CREATE TABLE pgv_meta.merge_requests (
    id              bigserial PRIMARY KEY,
    repository_id   uuid NOT NULL REFERENCES pgv_meta.repositories (id),
    source          text NOT NULL,
    target          text NOT NULL,
    title           text NOT NULL CHECK (title <> ''),
    description     text NOT NULL DEFAULT '',
    author_id       bigint NOT NULL REFERENCES pgv_meta.users (id),
    state           text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'merged', 'closed')),
    created_at      timestamptz NOT NULL DEFAULT now(),
    merged_commit   text,
    preview_status  text CHECK (preview_status IN ('running', 'clean', 'conflicts', 'failed')),
    preview_source  text,
    preview_target  text,
    preview_conflicts jsonb,
    preview_error   text,
    merge_status    text CHECK (merge_status IN ('running', 'failed')),
    merge_error     text,
    CHECK (source <> target)
);
CREATE TABLE pgv_meta.mr_approvals (
    mr_id        bigint NOT NULL REFERENCES pgv_meta.merge_requests (id),
    user_id      bigint NOT NULL REFERENCES pgv_meta.users (id),
    source_head  text NOT NULL,                 -- an approval counts only for the head it was given on
    at           timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (mr_id, user_id, source_head)
);
CREATE TABLE pgv_meta.mr_comments (
    id      bigserial PRIMARY KEY,
    mr_id   bigint NOT NULL REFERENCES pgv_meta.merge_requests (id),
    user_id bigint NOT NULL REFERENCES pgv_meta.users (id),
    body    text NOT NULL CHECK (body <> '' AND length(body) <= 20000),
    at      timestamptz NOT NULL DEFAULT now()
);
"""

_V10 = r"""
-- Phase 5e: per-conflict resolutions on merge requests (decision 66). Edited values are row data:
-- they are stored SEALED with the server's key (`sealed_values`), never readable in this database.
CREATE TABLE pgv_meta.mr_resolutions (
    mr_id         bigint NOT NULL REFERENCES pgv_meta.merge_requests (id),
    table_name    text NOT NULL,
    record        text NOT NULL,
    choice        text NOT NULL CHECK (choice IN ('ours', 'theirs', 'edit', 'drop', 'restore')),
    sealed_values text,
    user_id       bigint NOT NULL REFERENCES pgv_meta.users (id),
    at            timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (mr_id, table_name, record)
);
"""

MIGRATIONS: tuple[str, ...] = (_V1, _V2, _V3, _V4, _V5, _V6, _V7, _V8, _V9, _V10)    # MIGRATIONS[i] brings the database to version i + 1


@dataclass(frozen=True)
class RepositoryInfo:
    id: UUID
    name: str
    store_uri: str
    schema_name: str
    tracking: bool = False
    encryption_check: str | None = None       # set on a repository whose objects are encrypted (remotes)


@dataclass(frozen=True)
class Worktree:
    branch: str
    server_id: str
    database: str
    database_oid: int
    base_commit: str | None
    created_by_pgv: bool


@dataclass(frozen=True)
class Operation:
    id: int
    kind: str
    status: str
    detail: str | None
    error: str | None
    started_at: datetime
    finished_at: datetime | None


class MetadataStore:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def _connect(self, autocommit: bool = False) -> psycopg.Connection:
        conn = psycopg.connect(self._dsn, autocommit=autocommit)
        conn.execute("SET TimeZone = 'UTC'")
        return conn

    # -- schema migrations -------------------------------------------------------
    def schema_version(self) -> int:
        with self._connect() as c:
            if c.execute("SELECT to_regclass('pgv_meta.schema_version')").fetchone()[0] is None:
                return 0
            return c.execute("SELECT coalesce(max(version), 0) FROM pgv_meta.schema_version").fetchone()[0]

    def migrate(self) -> int:
        """Bring pgv_meta to the newest version.  Safe to call any number of
        times, from any number of processes at once."""
        with self._connect() as c, c.transaction():
            c.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
            c.execute("CREATE SCHEMA IF NOT EXISTS pgv_meta")
            c.execute("CREATE TABLE IF NOT EXISTS pgv_meta.schema_version "
                      "(version int PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
            current = c.execute("SELECT coalesce(max(version), 0) FROM pgv_meta.schema_version").fetchone()[0]
            if current > len(MIGRATIONS):
                raise RepositoryError(f"metadata database is at version {current}, newer than this pgv "
                                      f"(knows {len(MIGRATIONS)}); upgrade pgv")
            for version in range(current + 1, len(MIGRATIONS) + 1):
                c.execute(MIGRATIONS[version - 1])
                c.execute("INSERT INTO pgv_meta.schema_version (version) VALUES (%s)", (version,))
            return len(MIGRATIONS)

    # -- repositories ------------------------------------------------------------
    def create_repository(self, name: str, store_uri: str, schema_name: str,
                          worktree: Worktree | None = None) -> RepositoryInfo:
        """Create the repository and (optionally) its first worktree in ONE
        transaction, so a failure leaves neither behind."""
        info = RepositoryInfo(uuid.uuid4(), name, store_uri, schema_name)
        with self._connect() as c:
            try:
                with c.transaction():
                    c.execute("INSERT INTO pgv_meta.repositories (id, name, store_uri, schema_name) "
                              "VALUES (%s, %s, %s, %s)", (info.id, name, store_uri, schema_name))
                    if worktree is not None:
                        self._insert_worktree(c, info.id, worktree)
            except psycopg.errors.UniqueViolation:
                raise RepositoryError(f"a repository named {name!r} already exists") from None
        return info

    # -- worktrees -------------------------------------------------------------------
    @staticmethod
    def _insert_worktree(c: psycopg.Connection, repo: UUID, w: Worktree) -> None:
        c.execute("INSERT INTO pgv_meta.worktrees (repository_id, branch, server_id, database, database_oid, "
                  "base_commit, created_by_pgv) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                  (repo, w.branch, w.server_id, w.database, w.database_oid, w.base_commit, w.created_by_pgv))

    def add_worktree(self, repo: UUID, w: Worktree) -> None:
        with self._connect() as c:
            try:
                with c.transaction():
                    self._insert_worktree(c, repo, w)
            except psycopg.errors.UniqueViolation:
                raise RepositoryError(f"branch {w.branch!r} already has a working database, or database "
                                      f"{w.database!r} is already registered") from None

    def worktrees(self, repo: UUID) -> dict[str, Worktree]:
        with self._connect() as c:
            rows = c.execute("SELECT branch, server_id, database, database_oid, base_commit, created_by_pgv "
                             "FROM pgv_meta.worktrees WHERE repository_id = %s ORDER BY branch", (repo,)).fetchall()
        return {r[0]: Worktree(*r) for r in rows}

    def set_worktree_base(self, repo: UUID, branch: str, expected: str | None, new: str) -> None:
        """Move a worktree's base from `expected` to `new` (compare-and-swap)."""
        with self._connect() as c:
            cur = c.execute("UPDATE pgv_meta.worktrees SET base_commit = %s WHERE repository_id = %s AND branch = %s "
                            "AND base_commit IS NOT DISTINCT FROM %s", (new, repo, branch, expected))
            c.commit()
        if cur.rowcount != 1:
            raise BranchMovedError(f"the working database of {branch!r} changed meanwhile; its base was not moved")

    def remove_worktree(self, repo: UUID, branch: str) -> None:
        with self._connect() as c:
            c.execute("DELETE FROM pgv_meta.worktrees WHERE repository_id = %s AND branch = %s", (repo, branch))
            c.commit()

    # -- branches --------------------------------------------------------------------
    def create_branch(self, repo: UUID, name: str, commit_id: str) -> None:
        with self._connect() as c:
            cur = c.execute("INSERT INTO pgv_meta.refs (repository_id, kind, name, commit_id) "
                            "VALUES (%s, 'branch', %s, %s) ON CONFLICT DO NOTHING", (repo, name, commit_id))
            c.commit()
        if cur.rowcount != 1:
            raise RepositoryError(f"branch {name!r} already exists")

    def delete_branch(self, repo: UUID, name: str, expected: str) -> None:
        with self._connect() as c:
            cur = c.execute("DELETE FROM pgv_meta.refs WHERE repository_id = %s AND kind = 'branch' AND name = %s "
                            "AND commit_id = %s", (repo, name, expected))
            c.commit()
        if cur.rowcount != 1:
            raise BranchMovedError(f"branch {name!r} moved or vanished while it was being deleted; nothing deleted")

    def get_repository(self, name: str) -> RepositoryInfo:
        with self._connect() as c:
            row = c.execute("SELECT id, name, store_uri, schema_name, tracking, encryption_check "
                            "FROM pgv_meta.repositories "
                            "WHERE name = %s", (name,)).fetchone()
        if row is None:
            raise RepositoryError(f"no repository named {name!r}")
        return RepositoryInfo(*row)

    def set_chosen_key(self, repo: UUID, table: str, constraint: str, columns: tuple[str, ...]) -> None:
        with self._connect() as c:
            c.execute("INSERT INTO pgv_meta.chosen_keys (repository_id, table_name, constraint_name, columns) "
                      "VALUES (%s, %s, %s, %s) ON CONFLICT (repository_id, table_name) DO UPDATE "
                      "SET constraint_name = excluded.constraint_name, columns = excluded.columns",
                      (repo, table, constraint, list(columns)))

    def chosen_keys(self, repo: UUID) -> dict[str, tuple[str, tuple[str, ...]]]:
        with self._connect() as c:
            return {t: (k, tuple(cols)) for t, k, cols in c.execute(
                "SELECT table_name, constraint_name, columns FROM pgv_meta.chosen_keys WHERE repository_id = %s "
                "ORDER BY table_name", (repo,))}

    def set_tracking(self, repo: UUID, on: bool) -> None:
        with self._connect() as c:
            c.execute("UPDATE pgv_meta.repositories SET tracking = %s WHERE id = %s", (on, repo))

    def repository_names(self) -> list[str]:
        with self._connect() as c:
            return [r[0] for r in c.execute("SELECT name FROM pgv_meta.repositories ORDER BY name")]

    # -- refs and commits --------------------------------------------------------
    def branch_head(self, repo: UUID, branch: str) -> str | None:
        with self._connect() as c:
            row = c.execute("SELECT commit_id FROM pgv_meta.refs WHERE repository_id = %s AND kind = 'branch' "
                            "AND name = %s", (repo, branch)).fetchone()
        return row[0] if row else None

    def branches(self, repo: UUID) -> dict[str, str]:
        with self._connect() as c:
            return dict(c.execute("SELECT name, commit_id FROM pgv_meta.refs WHERE repository_id = %s "
                                  "AND kind = 'branch' ORDER BY name", (repo,)).fetchall())

    def publish(self, repo: UUID, commit_id: str, commit: Commit, branch: str, expected: str | None,
                worktree: str | None = None) -> None:
        """Record the commit and move `branch` from `expected` to it, in ONE
        transaction.  If the branch is no longer at `expected`, nothing is kept.
        With `worktree`, that worktree's base moves to the new commit in the
        same transaction (and only if it was still at `expected`)."""
        with self._connect() as c, c.transaction():
            c.execute("""INSERT INTO pgv_meta.commits
                         (repository_id, commit_id, manifest_id, message, author, committed_at, pg_major)
                         VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                      (repo, commit_id, commit.manifest, commit.message, commit.author, commit.time,
                       commit.pg_major))
            for position, parent in enumerate(commit.parents):
                c.execute("INSERT INTO pgv_meta.commit_parents (repository_id, commit_id, position, parent_id) "
                          "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING", (repo, commit_id, position, parent))
            if expected is None:
                cur = c.execute("INSERT INTO pgv_meta.refs (repository_id, kind, name, commit_id) "
                                "VALUES (%s, 'branch', %s, %s) ON CONFLICT DO NOTHING", (repo, branch, commit_id))
            else:
                cur = c.execute("UPDATE pgv_meta.refs SET commit_id = %s, version = version + 1, updated_at = now() "
                                "WHERE repository_id = %s AND kind = 'branch' AND name = %s AND commit_id = %s",
                                (commit_id, repo, branch, expected))
            if cur.rowcount != 1:
                raise BranchMovedError(f"branch {branch!r} moved while this commit was being prepared "
                                       f"(expected it at {expected[:12] if expected else 'nothing'}); "
                                       f"nothing was published")
            if worktree is not None:
                cur = c.execute("UPDATE pgv_meta.worktrees SET base_commit = %s WHERE repository_id = %s "
                                "AND branch = %s AND base_commit IS NOT DISTINCT FROM %s",
                                (commit_id, repo, worktree, expected))
                if cur.rowcount != 1:
                    raise BranchMovedError(f"working database of {worktree!r} changed while this commit was being "
                                           f"prepared; nothing was published")

    # -- remotes (decision 51) ------------------------------------------------------------
    def set_encryption_check(self, repo: UUID, value: str) -> None:
        """Mark a (new, empty) repository as encrypted with the key whose check value is `value`."""
        with self._connect() as c:
            if c.execute("UPDATE pgv_meta.repositories SET encryption_check = %s WHERE id = %s "
                         "AND encryption_check IS NULL", (value, repo)).rowcount != 1:
                raise RepositoryError("the repository is already marked as encrypted")

    def add_remote(self, repo: UUID, name: str, store_uri: str, metadata_dsn: str, remote_repo: str,
                   encrypted: bool = False) -> None:
        if conninfo_to_dict(metadata_dsn).get("password"):
            raise RepositoryError("refusing to store a connection string with a password; give the password "
                                  "through PGPASSWORD or PostgreSQL's password file instead")
        with self._connect() as c:
            try:
                c.execute("INSERT INTO pgv_meta.remotes (repository_id, name, store_uri, metadata_dsn, remote_repo, "
                          "encrypted) VALUES (%s, %s, %s, %s, %s, %s)",
                          (repo, name, store_uri, metadata_dsn, remote_repo, encrypted))
            except psycopg.errors.UniqueViolation:
                raise RepositoryError(f"a remote named {name!r} already exists") from None
            except psycopg.errors.CheckViolation:
                raise RepositoryError(f"{name!r} is not a valid remote name (letters, digits, _ . -)") from None

    def remotes(self, repo: UUID) -> dict[str, tuple[str, str, str, bool]]:
        """name -> (store uri, metadata dsn, repository name there, encrypted)."""
        with self._connect() as c:
            return {r[0]: (r[1], r[2], r[3], r[4]) for r in c.execute(
                "SELECT name, store_uri, metadata_dsn, remote_repo, encrypted FROM pgv_meta.remotes "
                "WHERE repository_id = %s ORDER BY name", (repo,))}

    def remove_remote(self, repo: UUID, name: str) -> None:
        with self._connect() as c, c.transaction():
            c.execute("DELETE FROM pgv_meta.refs WHERE repository_id = %s AND kind = 'remote' AND starts_with(name, %s)",
                      (repo, name + "/"))
            if c.execute("DELETE FROM pgv_meta.remotes WHERE repository_id = %s AND name = %s",
                         (repo, name)).rowcount != 1:
                raise RepositoryError(f"no remote named {name!r}")

    def remote_refs(self, repo: UUID) -> dict[str, str]:
        """"origin/main" -> commit, for every remote-tracking name."""
        with self._connect() as c:
            return dict(c.execute("SELECT name, commit_id FROM pgv_meta.refs WHERE repository_id = %s "
                                  "AND kind = 'remote' ORDER BY name", (repo,)).fetchall())

    def set_remote_refs(self, repo: UUID, remote: str, heads: dict[str, str]) -> None:
        """Replace remote `remote`'s tracking names by `heads` (branch -> commit), in one transaction."""
        with self._connect() as c, c.transaction():
            c.execute("DELETE FROM pgv_meta.refs WHERE repository_id = %s AND kind = 'remote' AND starts_with(name, %s)",
                      (repo, remote + "/"))
            for branch, commit_id in heads.items():
                c.execute("INSERT INTO pgv_meta.refs (repository_id, kind, name, commit_id) "
                          "VALUES (%s, 'remote', %s, %s)", (repo, f"{remote}/{branch}", commit_id))

    def set_remote_ref(self, repo: UUID, remote: str, branch: str, commit_id: str) -> None:
        with self._connect() as c:
            c.execute("INSERT INTO pgv_meta.refs (repository_id, kind, name, commit_id) VALUES (%s, 'remote', %s, %s) "
                      "ON CONFLICT (repository_id, kind, name) DO UPDATE SET commit_id = excluded.commit_id, "
                      "version = pgv_meta.refs.version + 1, updated_at = now()", (repo, f"{remote}/{branch}", commit_id))

    def register_commits(self, repo: UUID, commits: list[tuple[str, Commit]]) -> None:
        """Record commits copied from elsewhere (parents BEFORE children), without moving any branch."""
        with self._connect() as c, c.transaction():
            for commit_id, commit in commits:
                c.execute("""INSERT INTO pgv_meta.commits
                             (repository_id, commit_id, manifest_id, message, author, committed_at, pg_major)
                             VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                          (repo, commit_id, commit.manifest, commit.message, commit.author, commit.time,
                           commit.pg_major))
                for position, parent in enumerate(commit.parents):
                    c.execute("INSERT INTO pgv_meta.commit_parents (repository_id, commit_id, position, parent_id) "
                              "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING", (repo, commit_id, position, parent))

    def move_branch(self, repo: UUID, branch: str, expected: str | None, new: str) -> None:
        """Compare-and-swap a branch to an already recorded commit (creates it when `expected` is None)."""
        with self._connect() as c, c.transaction():
            if expected is None:
                cur = c.execute("INSERT INTO pgv_meta.refs (repository_id, kind, name, commit_id) "
                                "VALUES (%s, 'branch', %s, %s) ON CONFLICT DO NOTHING", (repo, branch, new))
            else:
                cur = c.execute("UPDATE pgv_meta.refs SET commit_id = %s, version = version + 1, updated_at = now() "
                                "WHERE repository_id = %s AND kind = 'branch' AND name = %s AND commit_id = %s",
                                (new, repo, branch, expected))
            if cur.rowcount != 1:
                raise BranchMovedError(f"branch {branch!r} moved meanwhile (expected it at "
                                       f"{expected[:12] if expected else 'nothing'}); nothing was changed")

    def commit_ids(self, repo: UUID) -> set[str]:
        with self._connect() as c:
            return {r[0] for r in c.execute("SELECT commit_id FROM pgv_meta.commits WHERE repository_id = %s",
                                            (repo,))}

    def commits_with_prefix(self, repo: UUID, prefix: str, limit: int = 11) -> list[str]:
        """This repository's commit ids starting with `prefix` (lowercase hex only, so LIKE sees no
        wildcards), at most `limit` of them."""
        if not prefix or any(ch not in "0123456789abcdef" for ch in prefix):
            raise ValueError("a commit id prefix is lowercase hexadecimal")
        with self._connect() as c:
            return [r[0] for r in c.execute(
                "SELECT commit_id FROM pgv_meta.commits WHERE repository_id = %s AND commit_id LIKE %s"
                " ORDER BY commit_id LIMIT %s", (repo, prefix + "%", limit))]

    # -- operations journal --------------------------------------------------------
    def start_operation(self, repo: UUID | None, kind: str, detail: str) -> int:
        with self._connect(autocommit=True) as c:      # visible immediately, survives a later failure
            return c.execute("INSERT INTO pgv_meta.operations (repository_id, kind, status, detail) "
                             "VALUES (%s, %s, 'running', %s) RETURNING id", (repo, kind, detail)).fetchone()[0]

    def finish_operation(self, op_id: int, status: str, detail: str | None = None, error: str | None = None) -> None:
        with self._connect(autocommit=True) as c:
            c.execute("UPDATE pgv_meta.operations SET status = %s, finished_at = now(), "
                      "detail = coalesce(%s, detail), error = %s WHERE id = %s", (status, detail, error, op_id))

    def set_operation_detail(self, op_id: int, detail: str) -> None:
        with self._connect(autocommit=True) as c:
            c.execute("UPDATE pgv_meta.operations SET detail = %s WHERE id = %s", (detail, op_id))

    def mark_abandoned(self, op_id: int) -> bool:
        """Mark a 'running' operation whose process is gone as failed/abandoned."""
        with self._connect(autocommit=True) as c:
            cur = c.execute("UPDATE pgv_meta.operations SET status = 'failed', finished_at = now(), "
                            "error = 'abandoned (its process ended without finishing)' "
                            "WHERE id = %s AND status = 'running'", (op_id,))
        return cur.rowcount == 1

    # -- locks ---------------------------------------------------------------------
    # PostgreSQL ADVISORY locks: named locks that PostgreSQL holds for a session until it
    # disconnects, whatever happens to the process (a crash ends the session, which frees them).
    @contextmanager
    def operation_locks(self, op_id: int, *, gc_shared: bool, wait: str = "30s") -> Iterator[None]:
        """Held for the whole life of an operation: the operation lock tells `doctor` the
        process is alive; the shared GC lock keeps `gc` from sweeping while objects are
        written but not yet published."""
        with self._connect(autocommit=True) as c:
            c.execute("SELECT set_config('lock_timeout', %s, false)", (wait,))
            c.execute("SELECT pg_advisory_lock(%s)", (OP_LOCK_BASE + op_id,))
            if gc_shared:
                try:
                    c.execute("SELECT pg_advisory_lock_shared(%s)", (GC_LOCK,))
                except psycopg.errors.LockNotAvailable:
                    raise RepositoryError(f"garbage collection is running; try again in a moment "
                                          f"(waited {wait})") from None
            yield

    def operation_alive(self, op_id: int) -> bool:
        with self._connect(autocommit=True) as c:
            got = c.execute("SELECT pg_try_advisory_lock(%s)", (OP_LOCK_BASE + op_id,)).fetchone()[0]
            if got:
                c.execute("SELECT pg_advisory_unlock(%s)", (OP_LOCK_BASE + op_id,))
        return not got

    @contextmanager
    def gc_exclusive(self, wait: str = "10s") -> Iterator[None]:
        with self._connect(autocommit=True) as c:
            c.execute("SELECT set_config('lock_timeout', %s, false)", (wait,))
            try:
                c.execute("SELECT pg_advisory_lock(%s)", (GC_LOCK,))
            except psycopg.errors.LockNotAvailable:
                raise RepositoryError(f"a commit or merge is writing objects; garbage collection waited {wait} "
                                      f"and gave up. Nothing was deleted; try again later.") from None
            yield

    def operations(self, repo: UUID) -> list[Operation]:
        with self._connect() as c:
            rows = c.execute("SELECT id, kind, status, detail, error, started_at, finished_at "
                             "FROM pgv_meta.operations WHERE repository_id = %s ORDER BY id", (repo,)).fetchall()
        return [Operation(*r) for r in rows]
