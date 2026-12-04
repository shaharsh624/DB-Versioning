"""Shared fixtures.  Integration tests need a REAL PostgreSQL server; if one
is not reachable the whole run stops with a clear message rather than
silently skipping.  Point PGV_TEST_DSN at any server where the user can
create databases (the default matches the local test setup)."""
from __future__ import annotations

import os
import time
import uuid

import psycopg
import pytest
from psycopg import errors, sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from pgv.postgres.connection import drop_database

# 127.0.0.1 rather than localhost: on Windows, localhost tries IPv6 first, which
# can hang (Docker Desktop) or add seconds to every connection.
ADMIN_DSN = os.environ.get("PGV_TEST_DSN", "postgresql://pgv:pgv@127.0.0.1:5432/postgres")


# Optional superuser connection, used ONLY to set up objects an ordinary user cannot create
# (tablespaces, foreign tables) for refusal tests.  pgv itself never runs with it (decision 41).
SUPERUSER_DSN = os.environ.get("PGV_TEST_SUPERUSER_DSN")


@pytest.fixture(scope="session", autouse=True)
def _require_postgres() -> None:
    try:
        with psycopg.connect(ADMIN_DSN, connect_timeout=5) as c:
            is_super = c.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]
    except psycopg.Error as exc:
        pytest.exit(f"PostgreSQL not reachable at PGV_TEST_DSN: {exc}", returncode=2)
    if is_super and os.environ.get("PGV_TEST_ALLOW_SUPERUSER") != "1":
        pytest.exit("PGV_TEST_DSN logs in as a SUPERUSER, so the tests could not notice code that needs superuser "
                    "rights (decision 41). Use an ordinary login with CREATEDB (scripts/setup_test_postgres.ps1 "
                    "creates pgv_app), or set PGV_TEST_ALLOW_SUPERUSER=1 to run anyway.", returncode=2)


@pytest.fixture
def superuser_dsn() -> str:
    if not SUPERUSER_DSN:
        pytest.fail("this test needs PGV_TEST_SUPERUSER_DSN (a superuser connection used only to set up "
                    "objects an ordinary user cannot create); scripts/setup_test_postgres.ps1 -Docker sets it")
    return SUPERUSER_DSN


class _Databases:
    def __init__(self) -> None:
        self.created: list[str] = []

    def create(self, prefix: str = "pgv_test") -> str:
        name = f"{prefix}_{uuid.uuid4().hex[:12]}"
        with psycopg.connect(ADMIN_DSN, autocommit=True) as c:
            # template0, like pgv itself: whatever an admin installed in template1 (an extension, say) must not
            # leak into the tests' databases
            c.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
        self.created.append(name)
        return make_conninfo(ADMIN_DSN, dbname=name)

    def clone(self, source_dsn: str, prefix: str = "pgv_clone") -> str:
        """New database with the same structure, data and sequence state.
        The source must have no open connections (PostgreSQL rule)."""
        src = conninfo_to_dict(source_dsn)["dbname"]
        name = f"{prefix}_{uuid.uuid4().hex[:12]}"
        for attempt in range(10):  # a background worker can briefly touch the source
            try:
                with psycopg.connect(ADMIN_DSN, autocommit=True) as c:
                    c.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}")
                              .format(sql.Identifier(name), sql.Identifier(src)))
                break
            except errors.ObjectInUse:
                if attempt == 9:
                    raise
                time.sleep(0.3)
        self.created.append(name)
        return make_conninfo(ADMIN_DSN, dbname=name)


@pytest.fixture
def databases():
    dbs = _Databases()
    yield dbs
    for name in dbs.created:
        try:
            drop_database(ADMIN_DSN, name)  # handles autovacuum for a non-superuser owner
        except psycopg.Error:
            if not SUPERUSER_DSN:           # e.g. a planted bug broke drop_database itself
                raise
            with psycopg.connect(SUPERUSER_DSN, autocommit=True) as su:
                su.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def create_database(databases):
    return databases.create
