"""Experiment E4: tables that reference themselves or each other.

department.head_id -> employee, employee.dept_id -> department   (a cycle)
employee.manager_id -> employee                                   (self reference)
"""
from __future__ import annotations

import psycopg
import pytest

from pgv.identity.logical import logical_rows
from pgv.identity.model import Record, Snapshot
from pgv.identity.reconciliation import capture_snapshot
from pgv.identity.remapping import materialize
from pgv.merge.data_merge import three_way_merge
from pgv.postgres.connection import connect
from pgv.postgres.restore import load_snapshot
from pgv.postgres.serialization import capture_rows, table_digest

SCHEMA = """
CREATE TABLE department (id serial PRIMARY KEY, name text NOT NULL UNIQUE,
                         head_id int, expected_head text);
CREATE TABLE employee (id serial PRIMARY KEY, name text NOT NULL UNIQUE,
                       manager_id int REFERENCES employee(id),
                       dept_id int REFERENCES department(id),
                       expected_manager text, expected_dept text);
ALTER TABLE department ADD CONSTRAINT dept_head_fk
  FOREIGN KEY (head_id) REFERENCES employee(id) {deferrable};
"""
# E1..E6: every manager has a HIGHER id than the people he manages, so a naive
# row-by-row load in id order would insert children before parents.
BASE_DATA = """
INSERT INTO department(name) VALUES ('Eng'), ('Sales'), ('HR');
INSERT INTO employee(name, manager_id, dept_id)
SELECT 'E' || g, CASE WHEN g = 6 THEN NULL WHEN g <= 2 THEN 5 ELSE 6 END, (g % 3) + 1
FROM generate_series(1, 6) g;
UPDATE employee e SET expected_manager = (SELECT name FROM employee m WHERE m.id = e.manager_id),
                      expected_dept    = (SELECT name FROM department d WHERE d.id = e.dept_id);
UPDATE department SET head_id = 6, expected_head = 'E6' WHERE name = 'Eng';
UPDATE department SET head_id = 5, expected_head = 'E5' WHERE name = 'Sales';
UPDATE department SET head_id = 4, expected_head = 'E4' WHERE name = 'HR';
"""
TABLES = ("department", "employee")


@pytest.fixture(params=["not deferrable", "deferrable"])
def base(request, databases):
    mode = "DEFERRABLE INITIALLY DEFERRED" if request.param == "deferrable" else ""
    dsn = databases.create("e4_base")
    with connect(dsn) as c:
        c.execute(SCHEMA.format(deferrable=mode))
        c.execute(BASE_DATA)
        c.commit()
        c0, _ = capture_snapshot(c)
    return dsn, c0, request.param == "deferrable"


def digests(conn):
    return {t: table_digest(capture_rows(conn, "public", t)) for t in TABLES}


def oracle(conn) -> tuple[int, int, int, int]:
    return conn.execute("""
      SELECT (SELECT count(*) FROM employee e
                LEFT JOIN employee m ON m.id = e.manager_id
                LEFT JOIN department d ON d.id = e.dept_id
              WHERE e.expected_manager IS NOT DISTINCT FROM m.name
                AND e.expected_dept    IS NOT DISTINCT FROM d.name),
             (SELECT count(*) FROM employee),
             (SELECT count(*) FROM department d LEFT JOIN employee h ON h.id = d.head_id
              WHERE d.expected_head IS NOT DISTINCT FROM h.name),
             (SELECT count(*) FROM department)""").fetchone()


def hire(conn, name, manager, dept):
    conn.execute("INSERT INTO employee(name, manager_id, dept_id, expected_manager, expected_dept) "
                 "SELECT %s, (SELECT id FROM employee WHERE name = %s), (SELECT id FROM department WHERE name = %s), %s, %s",
                 (name, manager, dept, manager, dept))


def test_snapshot_of_cyclic_schema_restores_with_constraints_intact(base, databases):
    dsn, c0, deferrable = base
    assert {t: len(r) for t, r in c0.tables.items()} == {"public.department": 3, "public.employee": 6}
    with connect(databases.clone(dsn, "e4_load")) as t:
        before = digests(t)
        load_snapshot(t, c0)                                   # used to raise CyclicDependencyError
        assert digests(t) == before
        assert oracle(t) == (6, 6, 3, 3)
        row = t.execute("SELECT convalidated, condeferrable, condeferred FROM pg_constraint "
                        "WHERE conname = 'dept_head_fk'").fetchone()
        assert row == (True, deferrable, deferrable)           # constraint is back, validated, same flavour
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            t.execute("INSERT INTO department(name, head_id) VALUES ('X', 9999)")
            t.execute("SET CONSTRAINTS ALL IMMEDIATE")
        t.rollback()


def test_bad_data_in_a_cycle_is_rejected_and_the_database_is_left_exactly_as_it_was(base, databases):
    dsn, c0, _ = base
    tables = {k: dict(v) for k, v in c0.tables.items()}
    uid, rec = next(iter(tables["public.department"].items()))
    vals = list(rec.values); vals[2] = "999"                   # head_id of a person who does not exist
    tables["public.department"][uid] = Record(uid, rec.pk, tuple(vals))
    broken = Snapshot(c0.meta, tables, c0.sequences)
    with connect(databases.clone(dsn, "e4_bad")) as t:
        before = digests(t)
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            load_snapshot(t, broken)
        assert digests(t) == before                            # data unchanged
        assert t.execute("SELECT count(*) FROM pg_constraint WHERE conname = 'dept_head_fk'").fetchone()[0] == 1


def test_merge_with_a_cycle_a_self_reference_and_colliding_keys(base, databases):
    dsn, c0, _ = base
    a, b = connect(databases.clone(dsn, "e4_a")), connect(databases.clone(dsn, "e4_b"))
    with a, b:
        a.execute("INSERT INTO department(name) VALUES ('Legal')")                       # id 4
        hire(a, "Ann", "E1", "Legal")                                                    # id 7
        a.execute("UPDATE department SET head_id = (SELECT id FROM employee WHERE name='Ann'), "
                  "expected_head = 'Ann' WHERE name = 'Legal'")
        a.commit()
        b.execute("INSERT INTO department(name) VALUES ('Ops')")                         # id 4  (collides)
        hire(b, "Ben", "E2", "Ops")                                                      # id 7  (collides)
        hire(b, "Bea", "Ben", "Ops")                                                     # id 8, manager = a NEW colliding row
        b.execute("UPDATE department SET head_id = (SELECT id FROM employee WHERE name='Ben'), "
                  "expected_head = 'Ben' WHERE name = 'Ops'")
        b.commit()
        ours, _ = capture_snapshot(a, parent=c0)
        theirs, _ = capture_snapshot(b, parent=c0)

    outcome = three_way_merge(c0, ours, theirs)
    assert outcome.conflicts == []
    merged, report = materialize(ours, theirs, outcome.merged)
    with connect(databases.clone(dsn, "e4_target")) as t:
        load_snapshot(t, merged)
        assert oracle(t) == (9, 9, 5, 5)                       # every manager / dept / head is who it should be
        pk = lambda table, name: t.execute(f"SELECT id FROM {table} WHERE name = %s", (name,)).fetchone()[0]  # noqa: E731
        assert (pk("employee", "Ann"), pk("department", "Legal")) == (7, 4)             # ours keep their numbers
        assert (pk("employee", "Bea"), pk("employee", "Ben"), pk("department", "Ops")) == (8, 9, 5)
        assert t.execute("SELECT manager_id FROM employee WHERE name = 'Bea'").fetchone()[0] == 9   # follows Ben to 9
        assert t.execute("SELECT d.head_id, e.id FROM department d, employee e "
                         "WHERE d.name = 'Ops' AND e.name = 'Ben'").fetchone() == (9, 9)
        again, rep = capture_snapshot(t, parent=merged)
        assert again == merged


def test_on_update_cascade_parent_key_change_is_flagged(databases):
    dsn = databases.create("e4_cascade")
    with connect(dsn) as c:
        c.execute("CREATE TABLE p (id int PRIMARY KEY, name text NOT NULL)")
        c.execute("CREATE TABLE c (id int PRIMARY KEY, p_id int NOT NULL REFERENCES p(id) ON UPDATE CASCADE)")
        c.execute("INSERT INTO p VALUES (1, 'one'), (2, 'two')")
        c.execute("INSERT INTO c VALUES (10, 1), (11, 1), (12, 2)")
        c.commit()
        c0, _ = capture_snapshot(c)
        c.execute("UPDATE p SET id = 100 WHERE id = 1")        # PostgreSQL rewrites c.p_id for 10 and 11
        c.commit()
        snap, report = capture_snapshot(c, parent=c0)
    assert any("public.p" in w for w in report.warnings)       # flagged, not silently accepted
    child = {r.pk: u for u, r in snap.tables["public.c"].items()}
    old_child = {r.pk: u for u, r in c0.tables["public.c"].items()}
    assert child == old_child                                  # children keep their identity ...
    old_p1 = next(u for u, r in c0.tables["public.p"].items() if r.pk == ("1",))
    new_ref = logical_rows(snap, "public.c")[child[("10",)]]["fk:c_p_id_fkey"]
    assert new_ref.uuid != old_p1                              # ... but now point at a NEW parent identity
