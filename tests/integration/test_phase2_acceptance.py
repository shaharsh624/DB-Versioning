"""Phase 2 acceptance tests (docs/PHASE2_SPEC.md section 7), numbered after the spec.

Judged without pgv's own comparison code wherever possible: the data-diff
oracle restores both commits into real databases and compares them by primary
key with plain SQL (`col::text`), the isolation checks use the server-side
fingerprints of tests/integration/oracle.py.
"""
from __future__ import annotations

import psycopg
import pytest
from psycopg import sql

from pgv.core.diff import commit_side, diff
from pgv.core.metadata import MetadataStore, Worktree
from pgv.core.repository import Repository
from pgv.core.schema_diff import schema_diff
from pgv.core.worktrees import Workspace, WorktreeMismatchError, database_name_for
from pgv.errors import BranchMovedError, DiffTooLargeError, RepositoryError
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from pgv.postgres.connection import drop_database
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import data_fingerprint

SHOP = """
CREATE TYPE tier AS ENUM ('free', 'pro');
CREATE SEQUENCE invoice_no START 500;
CREATE TABLE customer (id serial PRIMARY KEY, name text NOT NULL, email text UNIQUE, tier tier DEFAULT 'free',
                       credit numeric(10,2) DEFAULT 0 CHECK (credit >= 0), since timestamptz, prefs jsonb,
                       note text, code int);
CREATE TABLE invoice (id int PRIMARY KEY DEFAULT nextval('invoice_no'), customer_id int REFERENCES customer,
                      amount numeric NOT NULL, memo text);
CREATE TABLE legacy (id int PRIMARY KEY, x text);
CREATE INDEX customer_name ON customer (name);
INSERT INTO customer (name, email, credit, since, prefs, note, code)
SELECT 'c' || i, 'c' || i || '@x', i % 50, TIMESTAMPTZ '2024-01-01' + i * interval '1 hour',
       jsonb_build_object('n', i), CASE WHEN i % 4 = 0 THEN NULL ELSE E'note\t' || i END, i
FROM generate_series(1, 2000) i;
INSERT INTO invoice (customer_id, amount, memo) SELECT 1 + i % 2000, i * 1.25, 'm' || i FROM generate_series(1, 3000) i;
"""


@pytest.fixture
def ws(create_database, databases, tmp_path) -> Workspace:
    source = create_database("pgv_p2")
    run(source, SHOP)
    meta = MetadataStore(create_database("pgv_p2_meta"))
    repo = Repository.init(meta, LocalObjectStore(tmp_path / "objects"), "shop", source)[0]
    for b in ("a", "b", "feature", "release"):
        databases.created.append(database_name_for("shop", b))
    return Workspace(repo, source)


def run(dsn: str, statement: str) -> None:
    with connect(dsn) as c:
        c.execute(statement)
        c.commit()


def restored(ws: Workspace, commit: str, create_database) -> str:
    target = create_database("pgv_p2_view")
    ws.repo.restore(commit, target)
    return target


def rows_by_key(dsn: str, table: str) -> dict[str, dict[str, str | None]]:
    """Oracle: every row as {primary key: {column: value as text}}, straight from SQL."""
    with connect(dsn) as c:
        cols = [r[0] for r in c.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = "
                                        "'public' AND table_name = %s ORDER BY ordinal_position", (table,))]
        q = sql.SQL("SELECT {} FROM {}").format(
            sql.SQL(", ").join(sql.SQL("{}::text").format(sql.Identifier(col)) for col in cols), sql.Identifier(table))
        return {r[0]: dict(zip(cols, r)) for r in c.execute(q)}


# -- 1 -------------------------------------------------------------------------------------

def test_1_schema_diff_reports_exactly_the_ddl_that_was_run(ws):
    c1 = ws.commit("main", "base", "t").commit
    source = ws.dsn(ws.worktree("main"))
    run(source, """
        ALTER TYPE tier ADD VALUE 'enterprise';
        CREATE SEQUENCE ticket_no; ALTER SEQUENCE invoice_no CACHE 10;
        CREATE TABLE audit (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, what text);
        DROP TABLE legacy;
        ALTER TABLE customer ADD COLUMN phone text, DROP COLUMN code, ALTER COLUMN credit TYPE numeric(12,2),
              ALTER COLUMN tier SET DEFAULT 'pro', ALTER COLUMN email SET NOT NULL;
        ALTER TABLE customer DROP CONSTRAINT customer_credit_check, ADD CONSTRAINT customer_credit_check CHECK (credit >= -5);
        ALTER TABLE customer ADD CONSTRAINT customer_name_not_blank CHECK (name <> '');
        ALTER TABLE invoice DROP CONSTRAINT invoice_customer_id_fkey;
        DROP INDEX customer_name; CREATE INDEX customer_since ON customer (since);
        ALTER TABLE invoice ALTER COLUMN memo SET DEFAULT 'none';""")
    c2 = ws.commit("main", "schema changes", "t").commit
    got = {(c.what, c.name, c.change) for c in schema_diff(commit_side(ws.repo.store, c1).schema,
                                                           commit_side(ws.repo.store, c2).schema)}
    assert got == {
        ("enum", "tier", "changed"),
        ("sequence", "ticket_no", "added"), ("sequence", "invoice_no", "changed"),
        ("sequence", "audit_id_seq", "added"),
        ("table", "audit", "added"), ("table", "legacy", "removed"),
        ("column", "customer.phone", "added"), ("column", "customer.code", "removed"),
        ("column", "customer.credit", "changed"), ("column", "customer.tier", "changed"),
        ("column", "customer.email", "changed"), ("column", "invoice.memo", "changed"),
        ("constraint", "customer.customer_credit_check", "changed"),
        ("constraint", "customer.customer_name_not_blank", "added"),
        ("constraint", "invoice.invoice_customer_id_fkey", "removed"),
        ("index", "customer.customer_name", "removed"), ("index", "customer.customer_since", "added"),
    }


# -- 2 -------------------------------------------------------------------------------------

def test_2_data_diff_equals_an_sql_oracle(ws, create_database):
    source = ws.dsn(ws.worktree("main"))
    c1 = ws.commit("main", "base", "t").commit
    run(source, """
        UPDATE customer SET credit = credit + 1 WHERE id % 37 = 0;
        UPDATE customer SET note = NULL, prefs = '{"changed": true}' WHERE id % 53 = 0;
        UPDATE customer SET name = name || ' (renamed)', since = since + interval '1 day' WHERE id % 61 = 0;
        DELETE FROM invoice WHERE id % 41 = 0;
        DELETE FROM invoice WHERE customer_id % 97 = 0;
        DELETE FROM customer WHERE id % 97 = 0;
        INSERT INTO customer (name, email) SELECT 'new' || i, 'new' || i || '@x' FROM generate_series(1, 25) i;
        INSERT INTO invoice (customer_id, amount) SELECT 1, 9 FROM generate_series(1, 40);
        UPDATE invoice SET memo = E'tab\there' WHERE id % 113 = 0;""")
    c2 = ws.commit("main", "changes", "t").commit
    d = diff(commit_side(ws.repo.store, c1), commit_side(ws.repo.store, c2))
    old_db, new_db = restored(ws, c1, create_database), restored(ws, c2, create_database)
    for table in ("customer", "invoice"):
        a, b = rows_by_key(old_db, table), rows_by_key(new_db, table)
        expected_removed = {int(k) for k in a.keys() - b.keys()}
        expected_added = {int(k) for k in b.keys() - a.keys()}
        expected_changed = {int(k): {col for col in a[k] if a[k][col] != b[k][col]}
                            for k in a.keys() & b.keys() if a[k] != b[k]}
        t = d.tables[f"public.{table}"]
        assert {r.key for r in t.removed} == expected_removed and expected_removed
        assert {r.key for r in t.added} == expected_added and expected_added
        assert {c.new_key: {col for col, _, _ in c.columns} for c in t.changed} == expected_changed
        assert expected_changed
        for c in t.changed:                                  # text values agree with SQL's own text output
            for col, old_v, new_v in c.columns:
                if col in ("name", "note", "memo"):
                    assert (old_v, new_v) == (a[str(c.new_key)][col], b[str(c.new_key)][col])
    assert "public.legacy" not in d.tables


# -- 3 -------------------------------------------------------------------------------------

def test_3_two_branches_creating_staff_8_are_reported_as_different_records(create_database, databases, tmp_path):
    source = create_database("pgv_p2_staff")
    run(source, """CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL);
                   CREATE TABLE allocated_staff (id serial PRIMARY KEY, staff_id int NOT NULL REFERENCES staff, hours int);
                   INSERT INTO staff (name) SELECT 'Staff-' || i FROM generate_series(1, 7) i;
                   INSERT INTO allocated_staff (staff_id, hours) SELECT 1 + i % 7, i FROM generate_series(1, 80) i;""")
    repo = Repository.init(MetadataStore(create_database("pgv_p2_m")), LocalObjectStore(tmp_path / "o"), "st", source)[0]
    w = Workspace(repo, source)
    for b in ("a", "b"):
        databases.created.append(database_name_for("st", b))
    w.commit("main", "base", "t")
    wa, _ = w.checkout("a", create=True, from_ref="main")
    wb, _ = w.checkout("b", create=True, from_ref="main")
    run(w.dsn(wa), "INSERT INTO staff (name) VALUES ('Alice');"
                   "INSERT INTO allocated_staff (staff_id, hours) VALUES (8, 1), (8, 2), (3, 3)")
    run(w.dsn(wb), "INSERT INTO staff (name) VALUES ('Bob');"
                   "INSERT INTO allocated_staff (staff_id, hours) VALUES (8, 10), (2, 20), (8, 30), (8, 40)")
    for name, worktree in (("a", wa), ("b", wb)):
        with connect(w.dsn(worktree)) as c:
            assert c.execute("SELECT max(id) FROM staff").fetchone()[0] == 8      # both really got key 8
    ca, cb = w.commit("a", "Alice", "t").commit, w.commit("b", "Bob", "t").commit
    d = diff(commit_side(repo.store, ca), commit_side(repo.store, cb))
    staff, alloc = d.tables["public.staff"], d.tables["public.allocated_staff"]
    assert [k for k, _, _ in staff.shared_keys] == [8]
    assert staff.removed[0].values["name"] == "Alice" and staff.added[0].values["name"] == "Bob"
    assert staff.changed == [] and alloc.changed == []                 # never "edited": different records
    assert [r.key for r in alloc.removed] == [81, 82, 83] and [r.key for r in alloc.added] == [81, 82, 83, 84]
    assert [k for k, _, _ in alloc.shared_keys] == [81, 82, 83]


# -- 4 -------------------------------------------------------------------------------------

def test_4_branch_databases_are_isolated_and_switching_loses_nothing(ws):
    main_dsn = ws.dsn(ws.worktree("main"))
    c1 = ws.commit("main", "base", "t").commit
    main_before = data_fingerprint(main_dsn)
    feature, _ = ws.checkout("feature", create=True, from_ref="main")
    fdsn = ws.dsn(feature)
    run(fdsn, "UPDATE customer SET name = 'F' WHERE id = 1")
    f1 = ws.commit("feature", "feature 1", "t").commit
    run(fdsn, "DELETE FROM invoice WHERE id = 600")                 # left uncommitted on purpose
    pending = data_fingerprint(fdsn)
    assert data_fingerprint(main_dsn) == main_before                 # main never saw any of it
    run(main_dsn, "UPDATE customer SET name = 'M' WHERE id = 2")
    m2 = ws.commit("main", "main 2", "t").commit
    for _ in range(2):                                               # switch back and forth
        ws.checkout("main")
        ws.checkout("feature")
    assert data_fingerprint(fdsn) == pending                         # the uncommitted delete is still there
    f2 = ws.commit("feature", "feature 2", "t").commit
    assert [h for h, _ in ws.repo.log("feature")] == [f2, f1, c1]
    assert [h for h, _ in ws.repo.log("main")] == [m2, c1]
    with connect(fdsn) as c:
        assert c.execute("SELECT name FROM customer WHERE id IN (1, 2) ORDER BY id").fetchall() == [("F",), ("c2",)]


# -- 5 -------------------------------------------------------------------------------------

def test_5_a_lost_update_is_impossible(ws, databases, create_database):
    main_dsn = ws.dsn(ws.worktree("main"))
    c1 = ws.commit("main", "base", "t").commit
    # (a) structurally: one working database per branch
    with pytest.raises(RepositoryError, match="already has a working database"):
        ws.repo.meta.add_worktree(ws.repo.id, Worktree("main", "pg:x", "other_db", 1, c1, True))
    # (b) the base rule: the branch moves elsewhere (here: the low-level, single-database commit)
    copy = databases.clone(main_dsn)
    run(copy, "INSERT INTO customer (name, email) VALUES ('row r', 'r@x')")
    c2 = ws.repo.commit(copy, "adds r", "elsewhere", "main").commit
    run(main_dsn, "UPDATE customer SET name = 'stale edit' WHERE id = 1")
    with pytest.raises(BranchMovedError):
        ws.commit("main", "would undo r", "t")
    assert ws.repo.head("main") == c2 and ws.repo.meta.commit_ids(ws.repo.id) == {c1, c2}
    with connect(restored(ws, ws.repo.head("main"), create_database)) as c:     # r is still on main
        assert c.execute("SELECT count(*) FROM customer WHERE name = 'row r'").fetchone()[0] == 1


# -- 6 -------------------------------------------------------------------------------------

def test_6_uncommitted_work_unreachable_commits_and_impostor_databases_are_protected(ws):
    ws.commit("main", "base", "t")
    feature, _ = ws.checkout("feature", create=True, from_ref="main")
    run(ws.dsn(feature), "INSERT INTO legacy VALUES (1, 'x')")
    ws.commit("feature", "only on feature", "t")
    run(ws.dsn(feature), "DELETE FROM legacy")                       # uncommitted
    with pytest.raises(RepositoryError, match="uncommitted"):
        ws.remove("feature")
    with pytest.raises(RepositoryError, match="still has a working database"):
        ws.delete_branch("feature")
    ws.checkout("release", create=True, from_ref="main")
    with psycopg.connect(ADMIN_DSN, autocommit=True) as c:          # replace release's database by an impostor
        name = ws.worktree("release").database
        drop_database(ADMIN_DSN, name)
        c.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
    before = ws.repo.meta.commit_ids(ws.repo.id)
    with pytest.raises(WorktreeMismatchError):
        ws.commit("release", "into the impostor", "t", allow_empty=True)
    assert ws.repo.meta.commit_ids(ws.repo.id) == before
    ws.remove("feature", force=True)
    with pytest.raises(RepositoryError, match="unreachable"):
        ws.delete_branch("feature")
    assert ws.repo.head("feature") is not None


# -- 7 -------------------------------------------------------------------------------------

def test_7_diff_row_limit_and_stat(ws, tmp_path):
    main_dsn = ws.dsn(ws.worktree("main"))
    c1 = ws.commit("main", "base", "t").commit
    run(main_dsn, "UPDATE customer SET credit = credit + 1 WHERE id <= 300")
    c2 = ws.commit("main", "many", "t").commit
    old, new = commit_side(ws.repo.store, c1), commit_side(ws.repo.store, c2)
    with pytest.raises(DiffTooLargeError):
        diff(old, new, limit=100)
    stat = diff(old, new, limit=100, stat=True).tables["public.customer"]
    assert len(stat.changed) == 300 and stat.removed == [] and stat.added == []
    full = diff(old, new).tables["public.customer"]
    assert {c.new_key for c in full.changed} == {c.new_key for c in stat.changed}
