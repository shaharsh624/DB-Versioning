"""Three-way data merge on chunks (Phase 3 step C), against real PostgreSQL.

Each test builds real branch databases, commits them, plans the merge and loads
the plan into an empty database (a simple stand-in for step D's scratch
database), then checks the result with plain SQL.
"""
from __future__ import annotations

import pytest
from psycopg import sql

from pgv.core.ancestry import Ancestry
from pgv.core.diff import commit_side
from pgv.core.manifest import Commit, encode_commit, encode_manifest
from pgv.core.schema_merge import merge_schemas
from pgv.core.snapshotter import snapshot
from pgv.merge.three_way import MergeRefusedError, plan_merge
from pgv.postgres.connection import connect
from pgv.postgres.ddl import post_data, pre_data
from pgv.postgres.schema import pin_search_path
from pgv.storage.local import LocalObjectStore
from pgv.storage.object_store import ObjectKind
from tests.integration import scenario as sc
from datetime import datetime, timezone


@pytest.fixture
def store(tmp_path) -> LocalObjectStore:
    return LocalObjectStore(tmp_path / "objects")


def run(dsn: str, statement: str) -> None:
    with connect(dsn) as c:
        c.execute(statement)
        c.commit()


def commit(dsn: str, store, *parents: str, hints=None) -> str:
    parent = commit_side(store, parents[0]).manifest if parents else None
    with connect(dsn) as c:
        r = snapshot(c, store, parent=parent, identity_hints=hints)
    m = store.put(ObjectKind.MANIFEST, encode_manifest(r.manifest)).hash
    return store.put(ObjectKind.COMMIT, encode_commit(
        Commit(tuple(parents), m, "t", "t", datetime.now(timezone.utc), 16))).hash


def plan(store, base: str, ours: str, theirs: str, **kw):
    b, o, t = (commit_side(store, h) for h in (base, ours, theirs))
    merged, conflicts = merge_schemas(b.schema, o.schema, t.schema)
    assert conflicts == [], conflicts
    return plan_merge(b, o, t, merged, **kw)


def materialize(p, dsn: str) -> None:
    """Stand-in for step D: build the merged schema bare, COPY the plan, add constraints."""
    with connect(dsn) as c, c.transaction():
        pin_search_path(c, p.schema.name)
        for stmt in pre_data(p.schema):
            c.execute(stmt)
        for q in p.tables:
            for cols, rows in p.batches(q):
                with c.cursor() as cur, cur.copy(sql.SQL("COPY {} ({}) FROM STDIN").format(
                        sql.Identifier(*q.split(".")), sql.SQL(", ").join(map(sql.Identifier, cols)))) as cp:
                    for _, _, line in rows:
                        cp.write(line)
        for stmt in post_data(p.schema):
            c.execute(stmt)
        for n, s in p.sequences.items():
            c.execute("SELECT setval(%s::regclass, %s, %s)", (n, s.last_value, s.is_called))


def one(dsn: str, query: str):
    with connect(dsn) as c:
        return c.execute(query).fetchone()


# -- the Staff #8 scenario, two rounds --------------------------------------------------

def test_staff_8_scenario_and_a_second_merge(store, databases, create_database):
    base = create_database("pgv_m_base")
    with connect(base) as c:
        sc.build_base(c)
    c0 = commit(base, store)
    a, b = databases.clone(base, "pgv_m_a"), databases.clone(base, "pgv_m_b")
    with connect(a) as c:
        sc.branch_a_work(c)
    with connect(b) as c:
        sc.branch_b_work(c)
    a1, b1 = commit(a, store, c0), commit(b, store, c0)
    assert one(a, "SELECT id FROM staff WHERE name = 'Alice'") == one(b, "SELECT id FROM staff WHERE name = 'Bob'") == (8,)

    p = plan(store, c0, a1, b1)
    assert p.conflicts == []
    remaps = {(r.table, r.theirs_key): r.new_key for r in p.remaps}
    assert remaps[("public.staff", 8)] == 9                                     # Bob gets 9
    # A's 15 new allocations are 81-95, B's 20 are 81-100: only B's 81-95 collide; 96-100 are free on ours
    # and keep their numbers (decision 9), the 15 colliding ones get 101-115.
    assert sorted(k for (t, k) in remaps if t == "public.allocated_staff") == list(range(81, 96))
    assert sorted(v for (t, _), v in remaps.items() if t == "public.allocated_staff") == list(range(101, 116))
    assert not any(t in ("public.patent", "public.trademark") for t, _ in remaps)   # no collision there

    m_db = create_database("pgv_m_merged")
    materialize(p, m_db)
    with connect(m_db) as c:
        assert sc.counts(c) == {"staff": 9, "patent": 45, "trademark": 57, "allocated_staff": 115}
        sc.assert_all_relationships_correct(c)                                  # independent SQL oracle
        assert c.execute("SELECT id FROM staff WHERE name IN ('Alice', 'Bob') ORDER BY id").fetchall() == [(8,), (9,)]
        assert c.execute("SELECT nextval('staff_id_seq'), nextval('allocated_staff_id_seq')").fetchone() == (10, 116)
    m = commit(m_db, store, a1, b1, hints=p.new_records)       # the merge commit, with the merged identities
    assert Ancestry(store).merge_base(m, b1) == b1

    # round 2: B keeps working on its own branch (Bob is still 8 there); ours continues from the merge
    with connect(b) as c:
        c.execute("UPDATE staff SET role = 'senior' WHERE name = 'Bob'")
        sc.add_staff(c, "Bea")                                                  # gets 9 on B: collides with Bob
        sc.allocate(c, "Bob", "trademark", "B-Trademark-6")                     # key 101 on B
        sc.allocate(c, "Bea", "trademark", "Trademark-1")
        c.commit()
    with connect(m_db) as c:
        sc.add_staff(c, "Ann")
        c.commit()
    b2 = commit(b, store, b1)
    m2 = commit(m_db, store, m)
    assert Ancestry(store).merge_base(m2, b2) == b1
    p2 = plan(store, b1, m2, b2)
    assert p2.conflicts == []
    target = create_database("pgv_m_round2")
    materialize(p2, target)
    with connect(target) as c:
        sc.assert_all_relationships_correct(c)
        assert c.execute("SELECT id, role FROM staff WHERE name = 'Bob'").fetchone() == (9, "senior")
        # round 1's check called nextval('staff_id_seq') once (10 is burnt), so Ann got 11 on ours
        # and Bea, 9 on B, collides with Bob and is renumbered to the next free value: 12
        assert c.execute("SELECT id FROM staff WHERE name = 'Ann'").fetchone() == (11,)
        assert c.execute("SELECT id FROM staff WHERE name = 'Bea'").fetchone() == (12,)
        assert sc.counts(c) == {"staff": 11, "patent": 45, "trademark": 57, "allocated_staff": 117}


# -- row rules -------------------------------------------------------------------------------

SMALL = """
CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL, role text, city text);
CREATE TABLE alloc (id serial PRIMARY KEY, staff_id int REFERENCES staff, hours int);
INSERT INTO staff (name, role, city) SELECT 's' || i, 'r', 'c' FROM generate_series(1, 5) i;
INSERT INTO alloc (staff_id, hours) SELECT 1 + i % 5, i FROM generate_series(1, 10) i;
"""


@pytest.fixture
def three(store, databases, create_database):
    base = create_database("pgv_m_small")
    run(base, SMALL)
    c0 = commit(base, store)
    return base, c0, databases.clone(base, "pgv_m_o"), databases.clone(base, "pgv_m_t")


def test_column_level_merge_and_conflicts(store, three, create_database):
    base, c0, o, t = three
    run(o, "UPDATE staff SET role = 'lead' WHERE id = 1; UPDATE staff SET role = 'x' WHERE id = 2;"
           "UPDATE staff SET city = 'same' WHERE id = 3; DELETE FROM alloc WHERE id = 4;"
           "UPDATE alloc SET hours = 50 WHERE id = 5")
    run(t, "UPDATE staff SET city = 'Pune' WHERE id = 1; UPDATE staff SET role = 'y' WHERE id = 2;"
           "UPDATE staff SET city = 'same' WHERE id = 3; UPDATE alloc SET hours = 99 WHERE id = 4;"
           "DELETE FROM alloc WHERE id = 5")
    co, ct = commit(o, store, c0), commit(t, store, c0)
    p = plan(store, c0, co, ct)
    got = {(c.kind, c.table, c.ours_key, c.theirs_key, c.columns) for c in p.conflicts}
    assert got == {("modify/modify", "public.staff", 2, 2, ("role",)),
                   ("delete/modify", "public.alloc", None, 4, ()),
                   ("delete/modify", "public.alloc", 5, None, ())}
    for prefer, role2, alloc4, alloc5 in (("ours", "x", None, (50,)), ("theirs", "y", (99,), None)):
        p = plan(store, c0, co, ct, prefer=prefer)
        assert p.conflicts == []
        target = create_database("pgv_m_pref")
        materialize(p, target)
        assert one(target, "SELECT role, city FROM staff WHERE id = 1") == ("lead", "Pune")   # both sides kept
        assert one(target, "SELECT role FROM staff WHERE id = 2") == (role2,)
        assert one(target, "SELECT city FROM staff WHERE id = 3") == ("same",)
        assert one(target, "SELECT hours FROM alloc WHERE id = 4") == alloc4
        assert one(target, "SELECT hours FROM alloc WHERE id = 5") == alloc5


def test_foreign_keys_are_compared_by_identity(store, three):
    base, c0, o, t = three
    run(o, "INSERT INTO staff (name) VALUES ('Alice'); UPDATE alloc SET staff_id = 6 WHERE id = 1;"
           "UPDATE alloc SET staff_id = 3 WHERE id = 2")
    run(t, "INSERT INTO staff (name) VALUES ('Bob'); UPDATE alloc SET staff_id = 6 WHERE id = 1;"
           "UPDATE alloc SET staff_id = 3 WHERE id = 2")
    p = plan(store, c0, commit(o, store, c0), commit(t, store, c0))
    # alloc 1: both say "6", but Alice and Bob are different people -> conflict
    # alloc 2: both point at the same base staff 3 -> agreement
    assert [(c.kind, c.table, c.ours_key, c.columns) for c in p.conflicts] == \
        [("modify/modify", "public.alloc", 1, ("staff_id",))]


def test_dangling_reference_is_a_conflict(store, three):
    base, c0, o, t = three
    run(o, "INSERT INTO alloc (staff_id, hours) VALUES (5, 1)")                 # ours uses staff 5
    run(t, "DELETE FROM alloc WHERE staff_id = 5; DELETE FROM staff WHERE id = 5")   # theirs removes staff 5
    p = plan(store, c0, commit(o, store, c0), commit(t, store, c0))
    assert [(c.kind, c.table, c.columns) for c in p.conflicts] == [("dangling reference", "public.alloc", ("staff_id",))]


def test_a_column_added_on_one_side_gets_its_default_for_the_other_sides_rows(store, three, create_database):
    base, c0, o, t = three
    run(o, "INSERT INTO staff (name) VALUES ('from ours')")
    run(t, "ALTER TABLE staff ADD COLUMN active bool NOT NULL DEFAULT true; UPDATE staff SET active = false WHERE id = 1")
    p = plan(store, c0, commit(o, store, c0), commit(t, store, c0))
    assert p.conflicts == []
    target = create_database("pgv_m_col")
    materialize(p, target)
    assert one(target, "SELECT active FROM staff WHERE name = 'from ours'") == (True,)   # DEFAULT applied
    assert one(target, "SELECT active FROM staff WHERE id = 1") == (False,)
    assert one(target, "SELECT count(*) FROM staff") == (6,)


def test_collision_without_a_sequence_cannot_be_allocated(store, databases, create_database):
    base = create_database("pgv_m_noseq")
    run(base, "CREATE TABLE t (id int PRIMARY KEY, v text); INSERT INTO t VALUES (1, 'a')")
    c0 = commit(base, store)
    o, t = databases.clone(base), databases.clone(base)
    run(o, "INSERT INTO t VALUES (2, 'ours')")
    run(t, "INSERT INTO t VALUES (2, 'theirs')")
    p = plan(store, c0, commit(o, store, c0), commit(t, store, c0))
    assert [(c.kind, c.theirs_key) for c in p.conflicts] == [("cannot allocate key", 2)]


def test_shared_sequence_hands_out_each_number_once(store, databases, create_database):
    base = create_database("pgv_m_shared")
    run(base, "CREATE SEQUENCE ids; CREATE TABLE a (id int PRIMARY KEY DEFAULT nextval('ids'), v text);"
              "CREATE TABLE b (id int PRIMARY KEY DEFAULT nextval('ids'), v text);"
              "INSERT INTO a (v) VALUES ('a1'); INSERT INTO b (v) VALUES ('b2')")
    c0 = commit(base, store)
    o, t = databases.clone(base), databases.clone(base)
    run(o, "INSERT INTO a (v) VALUES ('oa3'); INSERT INTO b (v) VALUES ('ob4')")
    run(t, "INSERT INTO b (v) VALUES ('tb3'); INSERT INTO a (v) VALUES ('ta4')")
    p = plan(store, c0, commit(o, store, c0), commit(t, store, c0))
    assert p.conflicts == []
    target = create_database("pgv_m_shared_t")
    materialize(p, target)
    with connect(target) as c:
        ids = [r[0] for r in c.execute("SELECT id FROM a UNION ALL SELECT id FROM b")]
        # theirs inserted into b first, so its a-row got 4: the number ours already used in table b.
        # Numbers of one sequence must be unique across ALL tables that use it (decision 12).
        assert len(ids) == len(set(ids)) == 6                                 # never the same number twice
        assert c.execute("SELECT nextval('ids')").fetchone()[0] == max(ids) + 1


def test_cycles_and_self_references_with_colliding_keys(store, databases, create_database):
    base = create_database("pgv_m_cycle")
    run(base, """CREATE TABLE dept (id serial PRIMARY KEY, name text UNIQUE NOT NULL, head_id int);
                 CREATE TABLE emp (id serial PRIMARY KEY, name text UNIQUE NOT NULL, dept_id int REFERENCES dept,
                                   manager_id int REFERENCES emp);
                 ALTER TABLE dept ADD FOREIGN KEY (head_id) REFERENCES emp;
                 INSERT INTO dept (name) VALUES ('R&D'); INSERT INTO emp (name, dept_id) VALUES ('Root', 1);
                 UPDATE dept SET head_id = 1""")
    c0 = commit(base, store)
    o, t = databases.clone(base), databases.clone(base)
    run(o, "INSERT INTO dept (name) VALUES ('Sales'); INSERT INTO emp (name, dept_id, manager_id) VALUES ('Ann', 2, 1);"
           "UPDATE dept SET head_id = 2 WHERE name = 'Sales'")
    run(t, "INSERT INTO dept (name) VALUES ('Ops'); INSERT INTO emp (name, dept_id, manager_id) VALUES ('Ben', 2, 1);"
           "INSERT INTO emp (name, dept_id, manager_id) VALUES ('Bea', 2, 2); UPDATE dept SET head_id = 2 WHERE name = 'Ops'")
    p = plan(store, c0, commit(o, store, c0), commit(t, store, c0))
    assert p.conflicts == []
    target = create_database("pgv_m_cycle_t")
    materialize(p, target)
    with connect(target) as c:
        q = """SELECT e.name, d.name, m.name FROM emp e LEFT JOIN dept d ON d.id = e.dept_id
               LEFT JOIN emp m ON m.id = e.manager_id ORDER BY e.name"""
        assert c.execute(q).fetchall() == [("Ann", "Sales", "Root"), ("Bea", "Ops", "Ben"), ("Ben", "Ops", "Root"),
                                           ("Root", "R&D", None)]
        assert c.execute("SELECT d.name, e.name FROM dept d JOIN emp e ON e.id = d.head_id ORDER BY 1").fetchall() == \
            [("Ops", "Ben"), ("R&D", "Root"), ("Sales", "Ann")]


def test_unsupported_foreign_keys_are_refused(store, databases, create_database):
    base = create_database("pgv_m_fk")
    run(base, "CREATE TABLE p (id int PRIMARY KEY, code text UNIQUE); CREATE TABLE c (id int PRIMARY KEY, "
              "pcode text REFERENCES p(code))")
    c0 = commit(base, store)
    with pytest.raises(MergeRefusedError, match="primary key"):
        plan(store, c0, c0, c0)
