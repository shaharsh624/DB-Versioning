"""PostgreSQL 18 catalog changes (Pagila trial findings T2, T3; decision 69).

* PostgreSQL 18 stores an internal `pg_attver=<n>` entry in every column's attoptions.
* PostgreSQL 18 stores NOT NULL as named constraints (pg_constraint.contype = 'n').

The tests run on any server; the PostgreSQL 18 parts only bite there (run the suite with PGV_TEST_DSN
pointing at a PostgreSQL 18 server, e.g. the pgv-trial container).  The oracle (`full_state`) reads
pg_constraint directly, so the NOT NULL constraints' names must come back exactly."""
from __future__ import annotations

import pytest

from pgv.core.restorer import restore
from pgv.core.verify import verify_commit
from pgv.errors import UnsupportedSchemaError
from pgv.postgres.connection import connect
from pgv.postgres.schema import capture_schema, default_not_null_name
from pgv.storage.local import LocalObjectStore
from tests.integration.oracle import full_state
from tests.integration.test_snapshot_restore import publish, run, take

LONG_T = "t" * 30 + "_rentals_by_store_and_month_x"          # 59 bytes: the default name must be shortened
LONG_C = "c" * 25 + "_amount_including_tax_and_fees"       # 55 bytes
SCHEMA = f"""
CREATE TABLE film (id serial PRIMARY KEY, title text NOT NULL, year int NOT NULL, note text);
CREATE TABLE {LONG_T} (id int PRIMARY KEY, {LONG_C} numeric NOT NULL, "prénom_é" text NOT NULL);
CREATE TABLE "Mixed Case" ("Id" int PRIMARY KEY, "Some Col" text NOT NULL);
INSERT INTO film (title, year) SELECT 'f' || i, 2000 + i % 20 FROM generate_series(1, 200) i;
INSERT INTO {LONG_T} SELECT i, i * 1.5, 'n' || i FROM generate_series(1, 50) i;
INSERT INTO "Mixed Case" VALUES (1, 'a');
"""


def major(dsn: str) -> int:
    with connect(dsn) as c:
        return int(c.execute("SHOW server_version_num").fetchone()[0]) // 10000


def problems_of(dsn: str) -> list[str]:
    with connect(dsn) as c:
        try:
            capture_schema(c)
            return []
        except UnsupportedSchemaError as exc:
            return exc.problems


@pytest.fixture
def store(tmp_path):
    return LocalObjectStore(tmp_path / "objects")


def test_not_null_tables_commit_restore_and_verify_with_the_same_constraint_names(create_database, store):
    src = create_database("pgv_pg18")
    run(src, SCHEMA)
    r = take(src, store)
    c1 = publish(store, r)
    target = create_database("pgv_pg18_t")
    with connect(target) as c:
        restore(store, c1, c)
    assert full_state(target) == full_state(src)                 # includes every NOT NULL constraint's name
    assert verify_commit(store, c1).ok
    if major(src) >= 18:
        with connect(src) as c:
            names = {(t, n) for t, n in c.execute(
                "SELECT conrelid::regclass::text, conname FROM pg_constraint WHERE contype = 'n' "
                "AND connamespace = 'public'::regnamespace")}
        assert len(names) == 8                                     # 3 + 3 + 2, incl. primary-key columns
        assert any(len(n.encode()) == 63 for _, n in names)        # a shortened default name was exercised


def test_pgv_computes_the_default_name_exactly_as_postgresql_does(create_database):
    src = create_database("pgv_pg18_names")
    if major(src) < 18:
        pytest.skip("NOT NULL constraints have names only on PostgreSQL 18+")
    cases = [("t", "c"), (LONG_T, LONG_C), ("a" * 63, "b"), ("x", "y" * 63), ("tablé" * 12, "colé" * 15),
             ("é" * 31, "ü" * 31), ("Mixed Case", "Some Col")]
    with connect(src) as c:
        for t, col in cases:
            c.execute(f'CREATE TABLE "{t}" ("{col}" int NOT NULL)')
            pg = c.execute("SELECT conname FROM pg_constraint WHERE contype = 'n' AND conrelid = %s::regclass",
                           (f'"{t}"',)).fetchone()[0]
            real_t = c.execute("SELECT relname FROM pg_class WHERE oid = %s::regclass", (f'"{t}"',)).fetchone()[0]
            real_c = c.execute("SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum = 1",
                               (f'"{t}"',)).fetchone()[0]
            assert default_not_null_name(real_t, real_c) == pg, (t, col)


def test_postgresql_18_internal_column_marker_is_ignored_but_real_column_options_are_refused(create_database):
    src = create_database("pgv_pg18_opts")
    run(src, "CREATE TABLE t (id int PRIMARY KEY, n int)")
    if major(src) >= 18:
        with connect(src) as c:
            marks = c.execute("SELECT attoptions FROM pg_attribute WHERE attrelid = 't'::regclass AND attnum > 0")
            assert all(any(o.startswith("pg_attver=") for o in m or []) for (m,) in marks), \
                "this server no longer writes pg_attver: the test needs another way to exercise it"
    assert problems_of(src) == []
    run(src, "ALTER TABLE t ALTER COLUMN n SET (n_distinct = 5)")
    assert problems_of(src) == ["column t.n: column options (ALTER COLUMN ... SET (...)) are not supported"]


def test_not_null_constraints_pgv_cannot_reproduce_are_refused(create_database):
    src = create_database("pgv_pg18_refuse")
    if major(src) < 18:
        pytest.skip("named / NOT VALID / NO INHERIT NOT NULL constraints exist only on PostgreSQL 18+")
    run(src, "CREATE TABLE a (id int PRIMARY KEY, x int CONSTRAINT x_required NOT NULL)")
    p = problems_of(src)
    assert len(p) == 1 and "constraint x_required: a NOT NULL constraint with its own name" in p[0]
    assert "RENAME CONSTRAINT x_required TO a_x_not_null" in p[0]
    run(src, "ALTER TABLE a RENAME CONSTRAINT x_required TO a_x_not_null")
    assert problems_of(src) == []
    run(src, "ALTER TABLE a RENAME TO b")                           # the constraint keeps the old table's name
    assert any("constraint a_x_not_null: a NOT NULL constraint with its own name" in m for m in problems_of(src))
    run(src, "DROP TABLE b; CREATE TABLE c (id int PRIMARY KEY, y int);"
             "INSERT INTO c VALUES (1, NULL); ALTER TABLE c ADD CONSTRAINT c_y_not_null NOT NULL y NOT VALID")
    assert any("constraint c_y_not_null: NOT VALID" in m for m in problems_of(src))
    run(src, "DROP TABLE c; CREATE TABLE d (id int PRIMARY KEY, z int NOT NULL NO INHERIT)")
    assert any("NO INHERIT is not supported" in m for m in problems_of(src))
