"""Dropping a database as an ORDINARY user while another role's session is in it (decision 41).

This is what PostgreSQL's autovacuum worker does to a freshly loaded database:
a non-superuser may not end that session, so `DROP DATABASE ... WITH (FORCE)`
fails.  pgv must still drop its own scratch and working databases."""
from __future__ import annotations

import threading
import time

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from pgv.postgres.connection import drop_database
from tests.conftest import ADMIN_DSN


def test_drop_succeeds_once_another_roles_session_goes_away(create_database, superuser_dsn):
    name = conninfo_to_dict(create_database("pgv_drop"))["dbname"]
    other = psycopg.connect(make_conninfo(superuser_dsn, dbname=name), autocommit=True)   # like autovacuum

    def leave_soon():
        time.sleep(1.0)
        other.close()
    threading.Thread(target=leave_soon).start()
    drop_database(ADMIN_DSN, name)
    with psycopg.connect(ADMIN_DSN) as c:
        assert c.execute("SELECT count(*) FROM pg_database WHERE datname = %s", (name,)).fetchone() == (0,)
