"""Exact identity tracking, opt-in (Phase 4d, decision 50).

Snapshot comparison cannot see two things (context section 4):
  * a row deleted and re-inserted with the same key between two commits looks like an
    edit, so it wrongly keeps its old identity;
  * a primary-key change looks like delete + insert, so the record wrongly gets a NEW
    identity (and a merge cannot follow it).

With tracking, the working database itself records what happened:

  pgv_track.changes   one row per INSERT, DELETE, primary-key change (UPDATE that changes the
                      key) and TRUNCATE of a versioned table, written by a small AFTER trigger
                      on each table.  Updates that keep the key are not logged: they never
                      change identity, so they cost nothing.
  pgv_track.state     the commit the log is relative to (`base_commit`).

At commit time the log is read IN THE SAME SNAPSHOT as the data (a change is in the log
exactly when its effect is in the data, because both commit in the same transaction), and
REPLAYED key by key:

    INSERT k        k is a new record
    DELETE k        k is gone
    UPDATE a -> b   the record at a now lives at b (identity moves)
    TRUNCATE        every record is gone

The replay is then CHECKED against the data actually read; if they disagree (a trigger was
disabled, or a DEFERRABLE key let two rows share a key mid-statement), that table falls back
to snapshot comparison with a warning.  pgv never guesses.

After the commit is published, the rows that were read are deleted and `base_commit` moves
to the new commit.  If that clean-up fails, the next commit sees that the log is relative to
an older commit and falls back to comparison (with a warning) instead of replaying stale
entries.

The key text written by the trigger is computed with exactly the SQL that files rows into
chunks (KeySpec.key_text_sql), inside a function that pins the same session settings as
pgv's own connections (DateStyle, TimeZone...), so the user's session settings cannot change
it.  pgv's own resets (update, merge) suspend logging (`pgv.suspend`), then reinstall the
triggers and clear the log.

This MODIFIES the user's database (a schema, triggers, one extra row write per logged
change), so it is strictly opt-in: `pgv track enable` / `pgv track disable`.  The pgv_track
schema and its triggers are never versioned: capture recognises them by name and schema.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

import psycopg
from psycopg import sql

from pgv.core.keys import KeySpec
from pgv.postgres.connection import PINNED_SETTINGS
from pgv.postgres.schema import Schema, Table

SCHEMA = "pgv_track"
ROW_TRIGGER = "pgv_track"
TRUNCATE_TRIGGER = "pgv_track_truncate"
SUSPEND = "pgv.suspend"                # set (locally) to 'on' by pgv's own resets

NEW = "new"                            # replay origin: a new record (fresh identity)

_SETUP = """
CREATE SCHEMA IF NOT EXISTS pgv_track;
CREATE TABLE IF NOT EXISTS pgv_track.changes (
    seq      bigserial PRIMARY KEY,
    tbl      text NOT NULL,
    op       text NOT NULL CHECK (op IN ('I', 'D', 'U', 'T')),
    old_key  text,
    new_key  text
);
CREATE TABLE IF NOT EXISTS pgv_track.state (
    one          boolean PRIMARY KEY DEFAULT true CHECK (one),
    base_commit  text
);
COMMENT ON SCHEMA pgv_track IS 'pgv identity tracking (pgv track disable removes it); never versioned';
"""


def installed(conn: psycopg.Connection) -> bool:
    return conn.execute("SELECT to_regnamespace(%s) IS NOT NULL", (SCHEMA,)).fetchone()[0]


def function_name(table: str) -> str:
    """One trigger function per table (its key expression is compiled in), named stably."""
    return "log_" + hashlib.md5(table.encode("utf-8")).hexdigest()[:16]


def _spec(table: Table) -> KeySpec:
    return KeySpec(table.key_kind, table.pk, 0)


def _function_sql(table: Table) -> sql.Composed:
    spec = _spec(table)
    new_key, old_key = spec.key_text_sql("NEW"), spec.key_text_sql("OLD")
    settings = sql.SQL(" ").join(
        sql.SQL("SET {} = {}").format(sql.Identifier(k), sql.Literal(v))
        for k, v in PINNED_SETTINGS.items() if k not in ("client_encoding", "standard_conforming_strings"))
    return sql.SQL("""
CREATE OR REPLACE FUNCTION pgv_track.{fn}() RETURNS trigger LANGUAGE plpgsql
  {settings} SET search_path = pg_catalog AS $pgv$
BEGIN
  IF current_setting('pgv.suspend', true) = 'on' THEN
    RETURN NULL;
  END IF;
  IF TG_OP = 'INSERT' THEN
    INSERT INTO pgv_track.changes (tbl, op, new_key) VALUES ({tbl}, 'I', {new_key});
  ELSIF TG_OP = 'DELETE' THEN
    INSERT INTO pgv_track.changes (tbl, op, old_key) VALUES ({tbl}, 'D', {old_key});
  ELSIF TG_OP = 'UPDATE' THEN
    IF {old_key} IS DISTINCT FROM {new_key} THEN
      INSERT INTO pgv_track.changes (tbl, op, old_key, new_key) VALUES ({tbl}, 'U', {old_key}, {new_key});
    END IF;
  ELSIF TG_OP = 'TRUNCATE' THEN
    INSERT INTO pgv_track.changes (tbl, op) VALUES ({tbl}, 'T');
  END IF;
  RETURN NULL;
END $pgv$""").format(fn=sql.Identifier(function_name(table.name)), settings=settings,
                     new_key=new_key, old_key=old_key,
                     # the table's own name, not TG_TABLE_NAME: on a partitioned table PostgreSQL runs a copy
                     # of the trigger on each partition, where TG_TABLE_NAME is the partition (decision 72)
                     tbl=sql.Literal(table.name))


def ensure_triggers(conn: psycopg.Connection, schema: Schema) -> None:
    """Install (or refresh) the trigger of every versioned table.  Only tables whose trigger
    is missing are touched, because CREATE TRIGGER briefly locks the table against writes."""
    have = {r[0] for r in conn.execute("""
        SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_proc p ON p.oid = t.tgfoid
        WHERE c.relnamespace = %s::regnamespace AND t.tgname = %s AND p.pronamespace = %s::regnamespace""",
        (schema.name, ROW_TRIGGER, SCHEMA))}
    for table in schema.tables.values():
        conn.execute(_function_sql(table))        # cheap; keeps the key expression current
        if table.name in have:
            continue
        fn = sql.Identifier(SCHEMA, function_name(table.name))
        t = sql.Identifier(schema.name, table.name)
        conn.execute(sql.SQL("CREATE TRIGGER {} AFTER INSERT OR UPDATE OR DELETE ON {} "
                             "FOR EACH ROW EXECUTE FUNCTION {}()").format(sql.Identifier(ROW_TRIGGER), t, fn))
        conn.execute(sql.SQL("CREATE TRIGGER {} AFTER TRUNCATE ON {} "
                             "FOR EACH STATEMENT EXECUTE FUNCTION {}()").format(sql.Identifier(TRUNCATE_TRIGGER), t, fn))


def install(conn: psycopg.Connection, schema: Schema, base_commit: str | None) -> None:
    """Create the log and the triggers, with an empty log relative to `base_commit`.
    Runs in the caller's transaction."""
    conn.execute(_SETUP)
    ensure_triggers(conn, schema)
    restart(conn, base_commit)


def restart(conn: psycopg.Connection, base_commit: str | None) -> None:
    """Empty log, relative to `base_commit` (after a reset, the database IS that commit)."""
    conn.execute("DELETE FROM pgv_track.changes")
    conn.execute("INSERT INTO pgv_track.state (one, base_commit) VALUES (true, %s) "
                 "ON CONFLICT (one) DO UPDATE SET base_commit = excluded.base_commit", (base_commit,))


def remove(conn: psycopg.Connection, schema_name: str) -> None:
    """Remove every trace: the triggers, their functions, the schema.  No CASCADE: if anything
    else came to depend on pgv_track, PostgreSQL refuses and nothing changes."""
    if not installed(conn):
        return
    for (table, trigger) in conn.execute("""
            SELECT c.relname, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_proc p ON p.oid = t.tgfoid
            WHERE p.pronamespace = %s::regnamespace AND t.tgname IN (%s, %s)
              AND t.tgparentid = 0       -- a partition's copy goes with its parent's trigger""",
            (SCHEMA, ROW_TRIGGER, TRUNCATE_TRIGGER)).fetchall():
        conn.execute(sql.SQL("DROP TRIGGER {} ON {}").format(
            sql.Identifier(trigger), sql.Identifier(schema_name, table)))
    for (fn,) in conn.execute("SELECT p.oid::regprocedure::text FROM pg_proc p "
                              "WHERE p.pronamespace = %s::regnamespace", (SCHEMA,)).fetchall():
        conn.execute(f"DROP FUNCTION {fn}")
    conn.execute("DROP TABLE pgv_track.changes, pgv_track.state")
    conn.execute("DROP SCHEMA pgv_track")


def suspend(conn: psycopg.Connection) -> None:
    """For the rest of the current transaction, pgv's own writes are not logged."""
    conn.execute("SELECT set_config(%s, 'on', true)", (SUSPEND,))


# -- reading and replaying -----------------------------------------------------------------

@dataclass
class TrackLog:
    base_commit: str | None
    seqs: list[int] = field(default_factory=list)                 # every row read (to delete after publish)
    by_table: dict[str, list[tuple[str, str | None, str | None]]] = field(default_factory=dict)
    triggered: set[str] = field(default_factory=set)              # tables that HAVE the trigger


def read_log(conn: psycopg.Connection, schema_name: str) -> TrackLog | None:
    """Inside the capture's snapshot: the log and which tables are tracked (None: not installed)."""
    if not installed(conn):
        return None
    row = conn.execute("SELECT base_commit FROM pgv_track.state").fetchone()
    log = TrackLog(row[0] if row else None)
    for seq, tbl, op, old, new in conn.execute("SELECT seq, tbl, op, old_key, new_key FROM pgv_track.changes "
                                               "ORDER BY seq"):
        log.seqs.append(seq)
        log.by_table.setdefault(tbl, []).append((op, old, new))
    log.triggered = {r[0] for r in conn.execute("""
        SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_proc p ON p.oid = t.tgfoid
        WHERE c.relnamespace = %s::regnamespace AND p.pronamespace = %s::regnamespace AND t.tgname = %s
          AND t.tgenabled <> 'D'""", (schema_name, SCHEMA, ROW_TRIGGER))}
    return log


class Ambiguous(Exception):
    """The log cannot be replayed without guessing (e.g. two live records at one key)."""


@dataclass
class Replay:
    """Key -> where its record comes from: NEW, ("parent", old key), or None (no record).
    Keys not in `state` keep their parent identity, unless `truncated` (then they must not exist)."""
    state: dict
    truncated: bool


def replay(changes: list[tuple[str, str | None, str | None]], key_kind: str) -> Replay:
    def k(text: str | None):
        if text is None:
            raise Ambiguous("a logged change has no key")
        return int(text) if key_kind == "int" else text.encode("utf-8")

    state: dict = {}
    truncated = False

    def current(key):
        if key in state:
            return state[key]
        return None if truncated else ("parent", key)

    def place(key, origin) -> None:
        # a key that already holds a live record cannot receive another one: only possible
        # mid-statement with a DEFERRABLE key, where the order of the log is not the truth
        if key in state and state[key] is not None:
            raise Ambiguous("two records at one key")
        state[key] = origin

    for op, old, new in changes:
        if op == "T":
            state, truncated = {}, True
        elif op == "I":
            place(k(new), NEW)
        elif op == "D":
            state[k(old)] = None
        elif op == "U":
            ok, nk = k(old), k(new)
            origin = current(ok)
            state[ok] = None
            place(nk, origin)
    return Replay(state, truncated)


def consume(conn: psycopg.Connection, log: TrackLog, new_commit: str, schema: Schema) -> None:
    """After publishing: drop the log rows that were read, move the base, add triggers to
    tables that are new in this commit.  One transaction."""
    with conn.transaction():
        if not installed(conn):
            return
        conn.execute("DELETE FROM pgv_track.changes WHERE seq = ANY(%s)", (log.seqs,))
        conn.execute("UPDATE pgv_track.state SET base_commit = %s", (new_commit,))
        ensure_triggers(conn, schema)
