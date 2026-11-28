"""Phase 3 acceptance tests (docs/PHASE3_SPEC.md section 8), numbered after the spec.

Test 1 drives the real command line end to end; the others use the core API.
Relationships are judged by the Phase 0 SQL oracle (each allocation's note
names the staff and item it must point at), data by server-side fingerprints.
"""
from __future__ import annotations

import pytest
from psycopg.conninfo import make_conninfo
from typer.testing import CliRunner

from pgv.cli import config as cfgmod
from pgv.cli.main import EXIT_REFUSED, app
from pgv.core.ancestry import CrissCrossError
from pgv.core.manifest import decode_commit
from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.worktrees import Workspace, database_name_for
from pgv.merge.merger import MergeConflictsError, merge_into
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from pgv.storage.object_store import ObjectKind
from tests.integration import scenario as sc
from tests.integration.oracle import full_state

runner = CliRunner()


def run(dsn: str, statement: str) -> None:
    with connect(dsn) as c:
        c.execute(statement)
        c.commit()


def one(dsn: str, q: str):
    with connect(dsn) as c:
        return c.execute(q).fetchone()


def workspace(create_database, databases, tmp_path, name: str, ddl: str, branches=()) -> Workspace:
    source = create_database(f"pgv_p3_{name}")
    run(source, ddl)
    repo = Repository.init(MetadataStore(create_database(f"pgv_p3_{name}_meta")),
                           LocalObjectStore(tmp_path / name), name, source)[0]
    for b in branches:
        databases.created.append(database_name_for(name, b))
    ws = Workspace(repo, source)
    ws.commit("main", "base", "t")
    return ws


# -- 1 ---------------------------------------------------------------------------------------

def test_1_staff_8_scenario_through_the_command_line_two_rounds(tmp_path, create_database, databases):
    source = create_database("pgv_p3_cli")
    with connect(source) as c:
        sc.build_base(c)
    for b in ("a", "b"):
        databases.created.append(database_name_for("acme", b))
    env = {cfgmod.ENV_SERVER: source, cfgmod.ENV_META: create_database("pgv_p3_cli_meta")}

    def pgv(*args):
        r = runner.invoke(app, ["-C", str(tmp_path), *args], env=env)
        assert r.exit_code == 0, (args, r.output)
        return r.output

    def branch_db(b):
        return make_conninfo(source, dbname=database_name_for("acme", b))

    pgv("init", "--name", "acme")
    pgv("commit", "-m", "base: 7 staff, 40 patents, 50 trademarks, 80 allocations")
    pgv("checkout", "-b", "a")
    with connect(branch_db("a")) as c:
        sc.branch_a_work(c)
    pgv("commit", "-m", "A: Alice, 5 patents, 15 allocations")
    pgv("checkout", "main")
    pgv("checkout", "-b", "b", "--from", "main")
    with connect(branch_db("b")) as c:
        sc.branch_b_work(c)
    pgv("commit", "-m", "B: Bob, 7 trademarks, 20 allocations")
    assert one(branch_db("a"), "SELECT id FROM staff WHERE name = 'Alice'") == \
        one(branch_db("b"), "SELECT id FROM staff WHERE name = 'Bob'") == (8,)       # the collision

    pgv("checkout", "main")
    assert "fast-forward" in pgv("merge", "a")
    out = pgv("merge", "b")
    assert out.startswith("merge:") and "public.staff: 8 -> 9" in out and "working database updated" in out
    with connect(source) as c:
        assert sc.counts(c) == {"staff": 9, "patent": 45, "trademark": 57, "allocated_staff": 115}
        sc.assert_all_relationships_correct(c)
        assert c.execute("SELECT name FROM staff WHERE id IN (8, 9) ORDER BY id").fetchall() == [("Alice",), ("Bob",)]
        base_refs = c.execute("SELECT count(*) FROM allocated_staff WHERE id <= 80 AND staff_id <= 7").fetchone()[0]
        assert base_refs == 80                                                # base references untouched
        assert c.execute("SELECT nextval('staff_id_seq'), nextval('allocated_staff_id_seq')").fetchone() == (10, 116)
    assert "Merge:" in pgv("log")

    # round 2: B keeps working on its branch, where Bob is still 8; main adds Ann
    pgv("checkout", "b")
    with connect(branch_db("b")) as c:
        c.execute("UPDATE staff SET role = 'senior' WHERE name = 'Bob'")
        sc.add_staff(c, "Bea")
        sc.allocate(c, "Bea", "trademark", "Trademark-1")
        sc.allocate(c, "Bob", "trademark", "B-Trademark-6")
        c.commit()
    pgv("commit", "-m", "B round 2")
    pgv("checkout", "main")
    with connect(source) as c:
        sc.add_staff(c, "Ann")
        c.commit()
    pgv("commit", "-m", "main: Ann")
    assert "merge:" in pgv("merge", "b")
    with connect(source) as c:
        sc.assert_all_relationships_correct(c)
        assert c.execute("SELECT id, role FROM staff WHERE name = 'Bob'").fetchone() == (9, "senior")
        assert sc.counts(c) == {"staff": 11, "patent": 45, "trademark": 57, "allocated_staff": 117}
        ids = [r[0] for r in c.execute("SELECT id FROM staff")]
        assert len(ids) == len(set(ids)) == 11
    assert pgv("verify").startswith("ok:")


# -- 2 ---------------------------------------------------------------------------------------

def test_2_cycles_and_self_references_with_colliding_keys(create_database, databases, tmp_path):
    ws = workspace(create_database, databases, tmp_path, "cyc", """
        CREATE TABLE dept (id serial PRIMARY KEY, name text UNIQUE NOT NULL, head_id int);
        CREATE TABLE emp (id serial PRIMARY KEY, name text UNIQUE NOT NULL, dept_id int REFERENCES dept,
                          manager_id int REFERENCES emp);
        ALTER TABLE dept ADD FOREIGN KEY (head_id) REFERENCES emp;
        INSERT INTO dept (name) VALUES ('R&D'); INSERT INTO emp (name, dept_id) VALUES ('Root', 1);
        UPDATE dept SET head_id = 1""", ["f"])
    f, _ = ws.checkout("f", create=True, from_ref="main")
    run(ws.dsn(f), "INSERT INTO dept (name) VALUES ('Ops'); INSERT INTO emp (name, dept_id, manager_id) VALUES "
                   "('Ben', 2, 1), ('Bea', 2, 2); UPDATE dept SET head_id = 3 WHERE name = 'Ops'")
    main = ws.dsn(ws.worktree("main"))
    run(main, "INSERT INTO dept (name) VALUES ('Sales'); INSERT INTO emp (name, dept_id, manager_id) VALUES "
              "('Ann', 2, 1); UPDATE dept SET head_id = 2 WHERE name = 'Sales'")
    ws.commit("f", "f", "t"), ws.commit("main", "m", "t")
    r = merge_into(ws, "main", "f", author="t")
    assert r.kind == "merge" and {x.table for x in r.remaps} == {"public.dept", "public.emp"}
    with connect(main) as c:
        assert c.execute("""SELECT e.name, d.name, m.name FROM emp e JOIN dept d ON d.id = e.dept_id
                            LEFT JOIN emp m ON m.id = e.manager_id ORDER BY 1""").fetchall() == \
            [("Ann", "Sales", "Root"), ("Bea", "Ops", "Ben"), ("Ben", "Ops", "Root"), ("Root", "R&D", None)]
        assert c.execute("SELECT d.name, e.name FROM dept d JOIN emp e ON e.id = d.head_id ORDER BY 1").fetchall() == \
            [("Ops", "Bea"), ("R&D", "Root"), ("Sales", "Ann")]


# -- 3 ---------------------------------------------------------------------------------------

def test_3_sequences_shared_standalone_gaps_and_identity(create_database, databases, tmp_path):
    ws = workspace(create_database, databases, tmp_path, "seq", """
        CREATE SEQUENCE shared_seq; CREATE SEQUENCE standalone START 1000;
        CREATE SEQUENCE bounded START 500 MINVALUE 500;                     -- never used on either side
        CREATE TABLE sa (id int PRIMARY KEY DEFAULT nextval('shared_seq'), v text);
        CREATE TABLE sb (id int PRIMARY KEY DEFAULT nextval('shared_seq'), v text);
        CREATE TABLE ident (id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, v text);
        CREATE TABLE gappy (id serial PRIMARY KEY, v text);
        INSERT INTO sa (v) VALUES ('a1'); INSERT INTO sb (v) VALUES ('b2'); INSERT INTO ident (v) VALUES ('i1');
        INSERT INTO gappy (v) SELECT 'g' FROM generate_series(1, 10); DELETE FROM gappy WHERE id > 5""", ["f"])
    f, _ = ws.checkout("f", create=True, from_ref="main")
    run(ws.dsn(f), "INSERT INTO sb (v) VALUES ('f-b'); INSERT INTO sa (v) VALUES ('f-a'); INSERT INTO ident (v) "
                   "VALUES ('f-i'); SELECT nextval('standalone'); SELECT nextval('standalone')")
    main = ws.dsn(ws.worktree("main"))
    run(main, "INSERT INTO sa (v) VALUES ('m-a'); INSERT INTO sb (v) VALUES ('m-b'); INSERT INTO ident (v) "
              "VALUES ('m-i'); SELECT nextval('standalone'); INSERT INTO gappy (v) VALUES ('g11')")
    ws.commit("f", "f", "t"), ws.commit("main", "m", "t")
    merge_into(ws, "main", "f", author="t")
    with connect(main) as c:
        shared = [r[0] for r in c.execute("SELECT id FROM sa UNION ALL SELECT id FROM sb")]
        assert len(shared) == len(set(shared)) == 6                          # one counter across both tables
        assert c.execute("SELECT nextval('shared_seq')").fetchone()[0] == max(shared) + 1
        assert c.execute("SELECT nextval('standalone')").fetchone()[0] == 1002   # GREATEST(1000, 1001) + 1
        assert c.execute("SELECT nextval('bounded')").fetchone()[0] == 500      # untouched (setval(499) is illegal)
        assert c.execute("INSERT INTO ident (v) VALUES ('next') RETURNING id").fetchone()[0] == 4
        assert c.execute("INSERT INTO gappy (v) VALUES ('next') RETURNING id").fetchone()[0] == 12  # gaps not reused
        c.rollback()


# -- 4 ---------------------------------------------------------------------------------------

def test_4_conflicts_are_reported_and_prefer_resolves_only_row_conflicts(create_database, databases, tmp_path):
    ws = workspace(create_database, databases, tmp_path, "cfl", """
        CREATE TABLE staff (id serial PRIMARY KEY, name text, email text UNIQUE);
        CREATE TABLE alloc (id serial PRIMARY KEY, staff_id int REFERENCES staff, hours int);
        INSERT INTO staff (name, email) SELECT 's' || i, 's' || i || '@x' FROM generate_series(1, 5) i;
        INSERT INTO alloc (staff_id, hours) SELECT i, i FROM generate_series(1, 5) i""", ["f"])
    f, _ = ws.checkout("f", create=True, from_ref="main")
    main = ws.dsn(ws.worktree("main"))
    run(main, "UPDATE staff SET name = 'main' WHERE id = 1; DELETE FROM alloc WHERE id = 2;"
              "INSERT INTO alloc (staff_id, hours) VALUES (5, 50)")
    run(ws.dsn(f), "UPDATE staff SET name = 'feature' WHERE id = 1; UPDATE alloc SET hours = 20 WHERE id = 2;"
                   "DELETE FROM alloc WHERE staff_id = 5; DELETE FROM staff WHERE id = 5")
    head = ws.commit("main", "m", "t").commit
    ws.commit("f", "f", "t")
    before = full_state(main)
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "f", author="t")
    kinds = sorted(c.kind for c in exc.value.conflicts)
    assert kinds == ["dangling reference", "delete/modify", "modify/modify"]
    assert all(str(c) for c in exc.value.conflicts)                         # readable
    assert ws.repo.head("main") == head and full_state(main) == before
    with pytest.raises(MergeConflictsError) as exc:                          # prefer fixes rows, not the reference
        merge_into(ws, "main", "f", author="t", prefer="theirs")
    assert [c.kind for c in exc.value.conflicts] == ["dangling reference"]
    run(main, "DELETE FROM alloc WHERE staff_id = 5")                       # fix it on ours, then merge
    ws.commit("main", "fix", "t")
    r = merge_into(ws, "main", "f", author="t", prefer="theirs")
    assert r.kind == "merge"
    with connect(main) as c:
        assert c.execute("SELECT name FROM staff WHERE id = 1").fetchone() == ("feature",)
        assert c.execute("SELECT hours FROM alloc WHERE id = 2").fetchone() == (20,)
    # duplicate unique values are never auto-resolved
    run(main, "INSERT INTO staff (name, email) VALUES ('Carol', 'carol@x')")
    run(ws.dsn(ws.worktree("f")), "INSERT INTO staff (name, email) VALUES ('Carol too', 'carol@x')")
    ws.commit("main", "c1", "t"), ws.commit("f", "c2", "t")
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "f", author="t", prefer="theirs")
    assert [c.kind for c in exc.value.conflicts] == ["duplicate value"]


# -- 5 ---------------------------------------------------------------------------------------

def test_5_schema_changes_merge_or_are_refused(create_database, databases, tmp_path):
    ws = workspace(create_database, databases, tmp_path, "sch", """
        CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL);
        INSERT INTO staff (name) SELECT 's' || i FROM generate_series(1, 5) i""", ["f", "g"])
    f, _ = ws.checkout("f", create=True, from_ref="main")
    main = ws.dsn(ws.worktree("main"))
    run(main, "ALTER TABLE staff ADD COLUMN active bool NOT NULL DEFAULT true")
    run(ws.dsn(f), "CREATE TABLE audit (id serial PRIMARY KEY, what text); CREATE INDEX staff_name ON staff (name);"
                   "INSERT INTO staff (name) VALUES ('from f'); INSERT INTO audit (what) VALUES ('x')")
    ws.commit("main", "m", "t"), ws.commit("f", "f", "t")
    r = merge_into(ws, "main", "f", author="t")
    assert r.kind == "merge"
    with connect(main) as c:
        assert c.execute("SELECT active FROM staff WHERE name = 'from f'").fetchone() == (True,)   # its DEFAULT
        assert c.execute("SELECT count(*) FROM audit").fetchone() == (1,)
        assert c.execute("SELECT count(*) FROM pg_indexes WHERE indexname = 'staff_name'").fetchone() == (1,)
    g, _ = ws.checkout("g", create=True, from_ref="main")
    run(main, "ALTER TABLE staff ALTER COLUMN name TYPE varchar(50)")
    run(ws.dsn(g), "ALTER TABLE staff ALTER COLUMN name TYPE varchar(80)")
    head = ws.commit("main", "m2", "t").commit
    ws.commit("g", "g", "t")
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "g", author="t")
    assert [(c.what, c.name) for c in exc.value.conflicts] == [("column", "staff.name")]
    assert ws.repo.head("main") == head


# -- 6 ---------------------------------------------------------------------------------------

def test_6_a_failure_during_validation_publishes_nothing(create_database, databases, tmp_path, monkeypatch):
    ws = workspace(create_database, databases, tmp_path, "val", "CREATE TABLE t (id serial PRIMARY KEY, v text);"
                                                                "INSERT INTO t (v) VALUES ('a')", ["f"])
    f, _ = ws.checkout("f", create=True, from_ref="main")
    main = ws.dsn(ws.worktree("main"))
    run(main, "INSERT INTO t (v) VALUES ('m')")
    run(ws.dsn(f), "INSERT INTO t (v) VALUES ('f')")
    head = ws.commit("main", "m", "t").commit
    ws.commit("f", "f", "t")
    before, commits = full_state(main), ws.repo.meta.commit_ids(ws.repo.id)
    import pgv.merge.merger as merger_mod

    def boom(plan, conn):
        raise RuntimeError("simulated failure while building the merge result")
    monkeypatch.setattr(merger_mod, "build", boom)
    with pytest.raises(RuntimeError):
        merge_into(ws, "main", "f", author="t")
    assert ws.repo.head("main") == head and ws.repo.meta.commit_ids(ws.repo.id) == commits
    assert full_state(main) == before
    with connect(main) as c:
        assert c.execute("SELECT count(*) FROM pg_database WHERE datname LIKE 'val\\_merge\\_%'").fetchone() == (0,)
    assert ws.repo.meta.operations(ws.repo.id)[-1].status == "failed"


# -- 7 ---------------------------------------------------------------------------------------

def test_7_database_equals_the_merge_commit_fast_forward_update_and_criss_cross(create_database, databases, tmp_path):
    ws = workspace(create_database, databases, tmp_path, "upd", "CREATE TABLE t (id serial PRIMARY KEY, v text);"
                                                                "INSERT INTO t (v) SELECT 'v' FROM generate_series(1, 50)",
                   ["x", "y"])
    x, _ = ws.checkout("x", create=True, from_ref="main")
    y, _ = ws.checkout("y", create=True, from_ref="main")
    run(ws.dsn(x), "UPDATE t SET v = 'x' WHERE id = 1")
    run(ws.dsn(y), "UPDATE t SET v = 'y' WHERE id = 2")
    x1, y1 = ws.commit("x", "x1", "t").commit, ws.commit("y", "y1", "t").commit
    mx = merge_into(ws, "x", "y", author="t")
    view = create_database("pgv_p3_view")
    ws.repo.restore(mx.commit, view)
    assert full_state(ws.dsn(x)) == full_state(view)                         # database == merge commit
    assert merge_into(ws, "main", "x", author="t").kind == "fast-forward"
    assert full_state(ws.dsn(ws.worktree("main"))) == full_state(view)
    merge_into(ws, "y", x1, author="t")                                       # y merges x1: a criss-cross
    with pytest.raises(CrissCrossError):
        merge_into(ws, "x", "y", author="t")


# -- 8 ---------------------------------------------------------------------------------------

def test_8_merge_commit_has_two_parents_restores_and_verifies(create_database, databases, tmp_path):
    ws = workspace(create_database, databases, tmp_path, "two", "CREATE TABLE t (id serial PRIMARY KEY, v text);"
                                                                "INSERT INTO t (v) VALUES ('a')", ["f"])
    f, _ = ws.checkout("f", create=True, from_ref="main")
    run(ws.dsn(f), "INSERT INTO t (v) VALUES ('f')")
    run(ws.dsn(ws.worktree("main")), "INSERT INTO t (v) VALUES ('m')")
    m1, f1 = ws.commit("main", "m", "t").commit, ws.commit("f", "f", "t").commit
    r = merge_into(ws, "main", "f", author="t")
    assert decode_commit(ws.repo.store.get(r.commit, ObjectKind.COMMIT)).parents == (m1, f1)
    assert {h for h, _ in ws.repo.log("main")} >= {r.commit, m1, f1}
    fresh_store = LocalObjectStore(ws.repo.store.root)                       # objects only
    target = create_database("pgv_p3_from_objects")
    from pgv.core.restorer import restore
    with connect(target) as c:
        restore(fresh_store, r.commit, c)
    assert full_state(target) == full_state(ws.dsn(ws.worktree("main")))
    assert ws.repo.verify(r.commit).ok
