"""Bringing an EXISTING working database to the state of a commit, in place
(decision 32).  Used by `pgv update` (fast-forward), after a merge, and after a
fast-forward merge.

Everything runs in ONE transaction, then is verified like a restore (every
table re-read and fingerprinted, schema re-captured, sequences compared).  Any
failure rolls back and the database is exactly as before.

Two modes:
  reload   the schema is unchanged: drop only the foreign keys, TRUNCATE the
           versioned tables, COPY the commit's rows back in, re-add the foreign
           keys (PostgreSQL re-checks every row).  Tables keep their identity,
           GRANTs and comments.  Triggers, policies and row-level security are
           taken off first and put back after loading (a trigger must not fire on
           reloaded rows, a FORCEd policy must not filter them); materialized
           views are refreshed.
  rebuild  the schema changed: DROP the schema's versioned objects and create
           them again from the commit (the capture's refusals guarantee the schema
           holds nothing else).  GRANTs on them are lost; they were already
           reported as not versioned.  DROP is used WITHOUT CASCADE: if
           anything outside the schema depends on these tables (a view in
           another schema, say), PostgreSQL refuses and nothing changes.

The CALLER must make sure the database has no uncommitted work (see
worktrees.Workspace.update): a reset replaces the database's content.
A lock timeout makes a busy database fail fast instead of waiting forever.
"""
from __future__ import annotations

from dataclasses import dataclass

import psycopg
from psycopg import sql

from pgv.core import tracking
from pgv.core.restorer import load_table, verify_loaded, load_commit
from pgv.errors import RepositoryError
from pgv.postgres.connection import ensure_pinned
from pgv.postgres.ddl import post_data, pre_data
from pgv.postgres.objects import ordered
from pgv.postgres.schema import capture_schema, encode_schema, pin_search_path
from pgv.storage.object_store import ObjectStore

DEFAULT_LOCK_TIMEOUT = "5s"


@dataclass
class ResetResult:
    commit: str
    mode: str            # "reload" | "rebuild"
    rows: int


def reset_database(store: ObjectStore, commit_hash: str, conn: psycopg.Connection, *,
                   lock_timeout: str = DEFAULT_LOCK_TIMEOUT) -> ResetResult:
    ensure_pinned(conn)
    loaded = load_commit(store, commit_hash)
    schema, manifest = loaded.schema, loaded.manifest
    ns = schema.name
    conn.commit()
    try:
        with conn.transaction():
            conn.execute("SELECT set_config('lock_timeout', %s, true)", (lock_timeout,))
            tracking.suspend(conn)                  # pgv's own writes are not changes to track
            pin_search_path(conn, ns)
            current = capture_schema(conn, ns).schema          # refuses if the database holds unsupported objects
            if encode_schema(current) == loaded.schema_blob:
                mode = "reload"
                late = [o for o in ordered(schema.objects, "after data")
                        if o.kind in ("trigger", "policy", "row security")]
                for o in late:
                    for stmt in o.drop:
                        conn.execute(stmt)
                fks = [(t.name, c) for t in schema.tables.values() for c in t.constraints if c.kind == "f"]
                for table, c in fks:
                    conn.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                        sql.Identifier(ns, table), sql.Identifier(c.name)))
                if schema.tables:
                    conn.execute(sql.SQL("TRUNCATE {}").format(sql.SQL(", ").join(
                        sql.Identifier(ns, t) for t in schema.tables)))
                rows = sum(load_table(conn, store, schema, q, e) for q, e in manifest.tables.items())
                for table, c in fks:                            # re-validates every row
                    conn.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} ").format(
                        sql.Identifier(ns, table), sql.Identifier(c.name)) + sql.SQL(c.definition))
                for o in ordered(schema.objects, "after tables"):
                    for stmt in o.refresh:
                        conn.execute(stmt)
                for o in late:
                    for stmt in o.create:
                        conn.execute(stmt)
                for o in ordered(schema.objects, "after data"):  # dropping a trigger/policy dropped its comment
                    if o.kind == "comment":
                        for stmt in o.create:
                            conn.execute(stmt)
            else:
                mode = "rebuild"
                for o in reversed(ordered(current.objects, "after tables")):   # views first, then their bases
                    for stmt in o.drop:
                        conn.execute(stmt)
                if current.tables:                             # one statement: FKs between them are fine
                    conn.execute(sql.SQL("DROP TABLE {}").format(sql.SQL(", ").join(
                        sql.Identifier(ns, t) for t in current.tables)))
                left = [r[0] for r in conn.execute(
                    "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = %s AND c.relkind = 'S'", (ns,))]   # standalone sequences
                if left:
                    conn.execute(sql.SQL("DROP SEQUENCE {}").format(sql.SQL(", ").join(
                        sql.Identifier(ns, s) for s in left)))
                for o in ordered(current.objects, "before tables"):   # they use the domains
                    for stmt in o.drop:
                        conn.execute(stmt)
                if current.domains:                            # before enums: a domain may be based on one
                    conn.execute(sql.SQL("DROP DOMAIN {}").format(sql.SQL(", ").join(
                        sql.Identifier(ns, d) for d in current.domains)))
                for o in ordered(current.objects, "first"):  # after the tables and domains that call them
                    for stmt in o.drop:
                        conn.execute(stmt)
                if current.enums:
                    conn.execute(sql.SQL("DROP TYPE {}").format(sql.SQL(", ").join(
                        sql.Identifier(ns, e) for e in current.enums)))
                for stmt in pre_data(schema):
                    conn.execute(stmt)
                rows = sum(load_table(conn, store, schema, q, e) for q, e in manifest.tables.items())
                for stmt in post_data(schema):
                    conn.execute(stmt)
            for qname, state in manifest.sequences.items():
                conn.execute("SELECT setval(format('%%I.%%I', %s::text, %s::text)::regclass, %s, %s)",
                             (ns, qname.split(".", 1)[1], state.last_value, state.is_called))
            if tracking.installed(conn):            # the database IS this commit now: restart the log
                tracking.ensure_triggers(conn, schema)
                tracking.restart(conn, commit_hash)
            verify_loaded(conn, loaded)
    except psycopg.errors.LockNotAvailable:
        conn.rollback()
        raise RepositoryError(f"the database is busy (another session holds a lock for longer than "
                              f"{lock_timeout}); nothing was changed, try again") from None
    except psycopg.errors.DependentObjectsStillExist:
        conn.rollback()
        raise RepositoryError("objects outside the versioned schema depend on its tables (a view in another "
                              "schema?); the schema change cannot be applied in place. Nothing was changed.") from None
    except BaseException:
        conn.rollback()
        raise
    return ResetResult(commit_hash, mode, rows)
