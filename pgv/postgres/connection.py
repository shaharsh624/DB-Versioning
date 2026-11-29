"""Connections whose text output format is fixed.

PostgreSQL prints dates, intervals, floats and binary data differently
depending on session settings (DateStyle, TimeZone, ...).  If we saved text
produced under one setting and compared it with text produced under another,
identical data would look different.  So every connection pgv uses is
"pinned" to the settings below, and capture refuses to run otherwise.
"""
from __future__ import annotations

from contextlib import contextmanager

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from pgv.errors import SessionNotPinnedError

PINNED_SETTINGS: dict[str, str] = {
    "DateStyle": "ISO, YMD",
    "IntervalStyle": "iso_8601",
    "extra_float_digits": "1",  # shortest text that round-trips exactly
    "bytea_output": "hex",
    "TimeZone": "UTC",
    "client_encoding": "UTF8",
    "standard_conforming_strings": "on",
    "lc_monetary": "C",         # money prints its currency format from this locale (decision 48)
    # A row-level security policy must never silently HIDE rows from pgv: with this setting,
    # PostgreSQL raises an error instead of filtering (decision 49).
    "row_security": "off",
}


def pin_session(conn: psycopg.Connection) -> None:
    """Apply the pinned settings to an existing connection and verify them."""
    for name, value in PINNED_SETTINGS.items():
        conn.execute("SELECT set_config(%s, %s, false)", (name, value))
    conn.commit()
    ensure_pinned(conn)


def ensure_pinned(conn: psycopg.Connection) -> None:
    """Raise SessionNotPinnedError if any pinned setting has drifted."""
    wrong: list[str] = []
    for name, expected in PINNED_SETTINGS.items():
        actual = conn.execute("SELECT current_setting(%s)", (name,)).fetchone()[0]
        if actual.lower() != expected.lower():
            wrong.append(f"{name}: expected {expected!r}, found {actual!r}")
    if wrong:
        raise SessionNotPinnedError("; ".join(wrong))


def connect(dsn: str) -> psycopg.Connection:
    """Open a pinned connection (non-autocommit)."""
    conn = psycopg.connect(dsn)
    pin_session(conn)
    return conn


def mask_dsn(dsn: str) -> str:
    """A connection string safe to print or log: the password is replaced.
    Works for both URL form (postgresql://u:pw@h/db) and key=value form."""
    try:
        params = conninfo_to_dict(dsn)
    except psycopg.ProgrammingError:
        return "<unparseable connection string>"
    if "password" in params:
        params["password"] = "***"
    return make_conninfo(**{k: v for k, v in params.items() if v is not None})


def database_identity(conn: psycopg.Connection) -> tuple[str, str, int]:
    """(server id, database name, database OID) of the connected database.

    The server id is the cluster's system identifier, a random number chosen
    when the server was first created (initdb), so it is unique per server.
    OIDs are unique only within one server, and a dropped and re-created
    database gets a new one (decision 22)."""
    try:
        with conn.transaction():
            sysid = conn.execute("SELECT system_identifier FROM pg_control_system()").fetchone()[0]
        server = f"pg:{sysid}"
    except psycopg.errors.InsufficientPrivilege:
        server = f"host:{conn.info.host}:{conn.info.port}"     # weaker fallback
    name, oid = conn.execute("SELECT datname, oid FROM pg_database WHERE datname = current_database()").fetchone()
    conn.commit()
    return server, name, int(oid)


def drop_database(server_dsn: str, name: str, attempts: int = 20) -> None:
    """DROP DATABASE IF EXISTS, also for an ORDINARY (non-superuser) owner.

    `WITH (FORCE)` ends other sessions in the database first, but an ordinary
    role may not end sessions of other roles, and PostgreSQL's own autovacuum
    worker (which often starts on a freshly loaded database) counts as one:
    the forced drop then fails with "permission denied to terminate process".
    A plain DROP DATABASE asks autovacuum to stop by itself, which IS allowed,
    and fails with "is being accessed" while it finishes: so retry briefly."""
    import time
    from psycopg import errors, sql
    stmt = sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name))
    for attempt in range(attempts):
        with psycopg.connect(server_dsn, autocommit=True) as admin:
            try:
                admin.execute(stmt + sql.SQL(" WITH (FORCE)"))
                return
            except errors.InsufficientPrivilege:
                pass
            try:
                admin.execute(stmt)
                return
            except errors.ObjectInUse:
                if attempt == attempts - 1:
                    raise
        time.sleep(0.25)


def server_major(conn: psycopg.Connection) -> int:
    """PostgreSQL major version of the server, e.g. 16 for 16.14."""
    return conn.info.server_version // 10000


@contextmanager
def consistent_read(conn: psycopg.Connection):
    """One read-only REPEATABLE READ transaction: every query inside sees the
    same frozen state of the database, so a commit is one consistent moment."""
    conn.commit()  # make sure nothing is already open
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    conn.read_only = True
    try:
        yield conn
    finally:
        conn.rollback()  # nothing to save; this just ends the snapshot
        conn.isolation_level = None
        conn.read_only = None
