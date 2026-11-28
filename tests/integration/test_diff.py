"""Schema diff and data diff by record identity (Phase 2 step A)."""
from __future__ import annotations

import pytest

from pgv.core.diff import commit_side, diff, working_side
from pgv.core.manifest import SequenceState
from pgv.core.schema_diff import schema_diff
from pgv.errors import DiffTooLargeError
from pgv.postgres.connection import connect
from pgv.postgres.schema import Column, Constraint, Schema, Table
from pgv.storage.local import LocalObjectStore
from tests.integration.test_snapshot_restore import identities, publish, run, take

BASE = """
CREATE TYPE mood AS ENUM ('sad', 'ok');
CREATE SEQUENCE counter;
CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL, email text UNIQUE, age int CHECK (age > 0),
                    pad text, m mood);
CREATE TABLE gone (id int PRIMARY KEY);
CREATE INDEX staff_name ON staff (name);
INSERT INTO staff (name, email, age, pad) SELECT 'p' || i, 'p' || i || '@x', 20 + i % 40, repeat('x', 60)
  FROM generate_series(1, 3000) i;
"""


@pytest.fixture
def store(tmp_path) -> LocalObjectStore:
    return LocalObjectStore(tmp_path / "objects")


@pytest.fixture
def db(create_database) -> str:
    dsn = create_database("pgv_diff")
    run(dsn, BASE)
    return dsn


def commit(dsn, store, parent=None) -> tuple[str, object]:
    r = take(dsn, store, parent=parent.manifest if parent else None)
    return publish(store, r), r


# -- schema diff ------------------------------------------------------------------

def test_schema_diff_reports_exactly_the_changes_made(db, store):
    c1, r1 = commit(db, store)
    run(db, """
        ALTER TYPE mood ADD VALUE 'great';
        CREATE SEQUENCE fresh; ALTER SEQUENCE counter INCREMENT 5;
        ALTER TABLE staff ADD COLUMN joined date, DROP COLUMN pad, ALTER COLUMN age TYPE bigint,
                          ALTER COLUMN email SET NOT NULL, ALTER COLUMN name SET DEFAULT 'anon';
        ALTER TABLE staff DROP CONSTRAINT staff_age_check, ADD CONSTRAINT staff_age_check CHECK (age >= 18);
        CREATE INDEX staff_email_lower ON staff (lower(email)); DROP INDEX staff_name;
        DROP TABLE gone; CREATE TABLE fresh_table (id int PRIMARY KEY);""")
    c2, _ = commit(db, store, r1)
    got = {(c.what, c.name, c.change) for c in schema_diff(commit_side(store, c1).schema,
                                                           commit_side(store, c2).schema)}
    assert got == {
        ("enum", "mood", "changed"), ("sequence", "fresh", "added"), ("sequence", "counter", "changed"),
        ("column", "staff.joined", "added"), ("column", "staff.pad", "removed"),
        ("column", "staff.age", "changed"), ("column", "staff.email", "changed"), ("column", "staff.name", "changed"),
        ("constraint", "staff.staff_age_check", "changed"),
        ("index", "staff.staff_email_lower", "added"), ("index", "staff.staff_name", "removed"),
        ("table", "gone", "removed"), ("table", "fresh_table", "added"),
    }
    details = {c.name: c.detail for c in schema_diff(commit_side(store, c1).schema, commit_side(store, c2).schema)}
    assert "'integer' -> 'bigint'" in details["staff.age"]
    assert "not_null False -> True" in details["staff.email"]
    assert "increment 1 -> 5" in details["counter"]


def test_schema_diff_of_identical_schemas_is_empty(db, store):
    c1, r1 = commit(db, store)
    c2, _ = commit(db, store, r1)
    assert schema_diff(commit_side(store, c1).schema, commit_side(store, c2).schema) == []


def test_column_order_and_primary_key_changes():
    cols = (Column("id", "integer", True, None, None), Column("a", "text", False, None, None),
            Column("b", "text", False, None, None))
    old = Schema("public", tables={"t": Table("t", cols, "id", (Constraint("t_pkey", "p", "PRIMARY KEY (id)"),), ())})
    new = Schema("public", tables={"t": Table("t", (cols[0], cols[2], cols[1]), "a",
                                              (Constraint("t_pkey", "p", "PRIMARY KEY (a)"),), ())})
    changes = {(c.what, c.change) for c in schema_diff(old, new)}
    assert changes == {("column order", "changed"), ("primary key", "changed"), ("constraint", "changed")}


# -- data diff ----------------------------------------------------------------------

def test_data_diff_matches_rows_by_identity_and_reads_only_changed_chunks(db, store):
    c1, r1 = commit(db, store)
    run(db, "UPDATE staff SET name = 'renamed', age = 99 WHERE id = 3; UPDATE staff SET email = NULL WHERE id = 4;"
            "DELETE FROM staff WHERE id = 7; INSERT INTO staff (name) VALUES ('new1'), ('new2')")
    c2, _ = commit(db, store, r1)
    d = diff(commit_side(store, c1), commit_side(store, c2))
    t = d.tables["public.staff"]
    assert [(c.new_key, c.columns) for c in t.changed] == [
        (3, (("name", "p3", "renamed"), ("age", "23", "99"))),
        (4, (("email", "p4@x", None),))]
    assert [r.key for r in t.removed] == [7] and t.removed[0].values["name"] == "p7"
    assert [r.key for r in t.added] == [3001, 3002]
    assert t.key_changed == [] and t.shared_keys == []
    total = len(commit_side(store, c2).manifest.tables["public.staff"].chunks)
    assert t.chunks_skipped > 0 and t.chunks_read < total          # untouched chunks were not read
    assert set(d.tables) == {"public.staff"} and d.schema == []
    assert set(d.sequences) == {"public.staff_id_seq"}


def test_identical_states_give_an_empty_diff(db, store):
    c1, r1 = commit(db, store)
    c2, _ = commit(db, store, r1)
    d = diff(commit_side(store, c1), commit_side(store, c2))
    assert d.identical and d.tables == {}


def test_two_branches_creating_the_same_key_are_different_records(db, store, databases):
    base, rb = commit(db, store)
    other = databases.clone(db)
    run(db, "INSERT INTO staff (name) VALUES ('Alice on A')")         # both get key 3001
    run(other, "INSERT INTO staff (name) VALUES ('Bob on B')")
    a, _ = commit(db, store, rb)
    b, _ = commit(other, store, rb)
    t = diff(commit_side(store, a), commit_side(store, b)).tables["public.staff"]
    assert [r.key for r in t.removed] == [3001] and [r.key for r in t.added] == [3001]
    assert t.removed[0].values["name"] == "Alice on A" and t.added[0].values["name"] == "Bob on B"
    assert t.shared_keys == [(3001, t.removed[0].uuid, t.added[0].uuid)]
    assert t.removed[0].uuid != t.added[0].uuid and t.changed == []


def test_diff_of_an_uncommitted_working_database_writes_nothing(db, store):
    c1, r1 = commit(db, store)
    files = sorted(store.objects.rglob("*"))
    run(db, "UPDATE staff SET name = 'live' WHERE id = 10")
    with connect(db) as conn, working_side(conn, store, "public", r1.manifest) as live:
        d = diff(commit_side(store, c1), live)
    assert [(c.new_key, c.columns) for c in d.tables["public.staff"].changed] == [(10, (("name", "p10", "live"),))]
    assert sorted(store.objects.rglob("*")) == files


def test_row_limit_and_stat_mode(db, store):
    c1, r1 = commit(db, store)
    run(db, "UPDATE staff SET age = age + 1 WHERE id <= 50")
    c2, _ = commit(db, store, r1)
    with pytest.raises(DiffTooLargeError):
        diff(commit_side(store, c1), commit_side(store, c2), limit=10)
    t = diff(commit_side(store, c1), commit_side(store, c2), limit=10, stat=True).tables["public.staff"]
    assert len(t.changed) == 50 and all(c.columns == () for c in t.changed)


def test_added_column_is_a_schema_change_not_a_row_change(db, store):
    c1, r1 = commit(db, store)
    run(db, "ALTER TABLE staff ADD COLUMN flag bool DEFAULT true")
    c2, _ = commit(db, store, r1)
    d = diff(commit_side(store, c1), commit_side(store, c2))
    assert ("column", "staff.flag", "added") in {(c.what, c.name, c.change) for c in d.schema}
    assert "public.staff" not in d.tables


def test_tables_with_different_chunk_widths(create_database, store):
    small, big = create_database("pgv_w1"), create_database("pgv_w2")
    ddl = "CREATE TABLE t (id int PRIMARY KEY, v text);"
    run(small, ddl + "INSERT INTO t SELECT i, 'v' || i FROM generate_series(1, 20) i")
    run(big, ddl + "INSERT INTO t SELECT i, repeat('v', 200) FROM generate_series(1, 5000) i")
    a, ra = commit(small, store)
    b, rb = commit(big, store)
    assert ra.manifest.tables["public.t"].width != rb.manifest.tables["public.t"].width
    t = diff(commit_side(store, a), commit_side(store, b)).tables["public.t"]
    assert len(t.removed) == 20 and len(t.added) == 5000 and len(t.shared_keys) == 20   # independent records


def test_diff_can_be_limited_to_tables_and_parts(db, store):
    c1, r1 = commit(db, store)
    run(db, "UPDATE staff SET name = 'x' WHERE id = 1; ALTER TABLE staff ADD COLUMN z int")
    c2, _ = commit(db, store, r1)
    old, new = commit_side(store, c1), commit_side(store, c2)
    assert diff(old, new, include_data=False).tables == {}
    assert diff(old, new, include_schema=False).schema == []
    assert diff(old, new, tables={"public.gone"}).tables == {}


def test_sequence_state_changes_are_reported(db, store):
    c1, r1 = commit(db, store)
    run(db, "SELECT nextval('counter')")
    c2, _ = commit(db, store, r1)
    d = diff(commit_side(store, c1), commit_side(store, c2))
    assert d.sequences == {"public.counter": (SequenceState(1, False), SequenceState(1, True))}


def test_same_record_with_a_new_key_is_reported_as_key_changed(db, store):
    """Linear history never renumbers; a Phase 3 merge will.  Simulate it: the
    row moves from key 5 to 99999 and keeps its record UUID."""
    c1, r1 = commit(db, store)
    old_uuid = identities(store, r1.manifest, "public.staff")[5]
    run(db, "UPDATE staff SET id = 99999, name = 'moved' WHERE id = 5")
    r2 = take(db, store, parent=r1.manifest, new_uuid=lambda: old_uuid)
    c2 = publish(store, r2)
    t = diff(commit_side(store, c1), commit_side(store, c2)).tables["public.staff"]
    assert t.removed == [] and t.added == []
    assert [(c.uuid, c.old_key, c.new_key) for c in t.key_changed] == [(old_uuid, 5, 99999)]
    assert ("name", "p5", "moved") in t.key_changed[0].columns
