"""Merge orchestration through real working databases (Phase 3 step D)."""
from __future__ import annotations

import psycopg
import pytest

from pgv.core.manifest import decode_commit
from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.worktrees import Workspace, database_name_for
from pgv.errors import RepositoryError
from pgv.merge.merger import MergeConflictsError, merge_into
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from pgv.storage.object_store import ObjectKind
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import full_state

SCHEMA = """
CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL, email text UNIQUE, role text, city text,
                    CHECK (role <> city));
CREATE UNIQUE INDEX staff_email_ci ON staff (lower(email));
CREATE TABLE alloc (id serial PRIMARY KEY, staff_id int NOT NULL REFERENCES staff, hours int);
INSERT INTO staff (name, email) SELECT 's' || i, 's' || i || '@x' FROM generate_series(1, 20) i;
INSERT INTO alloc (staff_id, hours) SELECT 1 + i % 20, i FROM generate_series(1, 40) i;
"""


def run(dsn: str, statement: str) -> None:
    with connect(dsn) as c:
        c.execute(statement)
        c.commit()


@pytest.fixture
def ws(create_database, databases, tmp_path):
    source = create_database("pgv_mg")
    run(source, SCHEMA)
    repo = Repository.init(MetadataStore(create_database("pgv_mg_meta")), LocalObjectStore(tmp_path / "o"),
                           "mg", source)[0]
    databases.created.append(database_name_for("mg", "feature"))
    w = Workspace(repo, source)
    w.commit("main", "base", "t")
    w.checkout("feature", create=True, from_ref="main")
    yield w
    for name in scratch_databases():          # only ever non-empty when a planted bug skips the cleanup
        w._drop(name)


def db(ws: Workspace, branch: str) -> str:
    return ws.dsn(ws.worktree(branch))


def scratch_databases() -> list[str]:
    with psycopg.connect(ADMIN_DSN) as c:
        return [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'mg\\_merge\\_%'")]


def test_a_merge_publishes_a_two_parent_commit_and_updates_the_database(ws, create_database):
    run(db(ws, "feature"), "INSERT INTO staff (name, email) VALUES ('Bob', 'bob@x');"
                           "INSERT INTO alloc (staff_id, hours) VALUES (21, 700); UPDATE staff SET city = 'Pune' WHERE id = 1")
    run(db(ws, "main"), "INSERT INTO staff (name, email) VALUES ('Alice', 'alice@x'); UPDATE staff SET role = 'lead' WHERE id = 1")
    ours, theirs = ws.commit("main", "alice", "t").commit, ws.commit("feature", "bob", "t").commit
    r = merge_into(ws, "main", "feature", author="t")
    assert r.kind == "merge" and r.worktree_updated and scratch_databases() == []
    assert decode_commit(ws.repo.store.get(r.commit, ObjectKind.COMMIT)).parents == (ours, theirs)
    assert ws.repo.head("main") == r.commit and ws.worktree("main").base_commit == r.commit
    assert [(x.table, x.theirs_key, x.new_key) for x in r.remaps] == [("public.staff", 21, 22)]
    with connect(db(ws, "main")) as c:
        assert c.execute("SELECT id, name FROM staff WHERE id > 20 ORDER BY id").fetchall() == [(21, "Alice"), (22, "Bob")]
        assert c.execute("SELECT s.name FROM alloc a JOIN staff s ON s.id = a.staff_id WHERE a.hours = 700").fetchone() == ("Bob",)
        assert c.execute("SELECT role, city FROM staff WHERE id = 1").fetchone() == ("lead", "Pune")
    target = create_database("pgv_mg_view")
    ws.repo.restore(r.commit, target)                                 # restorable from objects alone
    assert full_state(target) == full_state(db(ws, "main"))
    assert ws.repo.verify(r.commit).ok
    assert ws.status("main").clean


def test_fast_forward_and_up_to_date(ws):
    run(db(ws, "feature"), "UPDATE staff SET name = 'ff' WHERE id = 2")
    f1 = ws.commit("feature", "f", "t").commit
    r = merge_into(ws, "main", "feature", author="t")
    assert (r.kind, r.commit, ws.repo.head("main")) == ("fast-forward", f1, f1)
    with connect(db(ws, "main")) as c:
        assert c.execute("SELECT name FROM staff WHERE id = 2").fetchone() == ("ff",)
    assert merge_into(ws, "main", "feature", author="t").kind == "up to date"
    assert merge_into(ws, "feature", "main", author="t").kind == "up to date"


def _assert_nothing_published(ws, before_head, before_state):
    assert ws.repo.head("main") == before_head and ws.worktree("main").base_commit == before_head
    assert full_state(db(ws, "main")) == before_state and scratch_databases() == []


def test_two_carols_are_a_readable_conflict(ws):
    run(db(ws, "feature"), "INSERT INTO staff (name, email) VALUES ('Carol B', 'carol@x')")
    run(db(ws, "main"), "INSERT INTO staff (name, email) VALUES ('Carol A', 'carol@x')")
    head = ws.commit("main", "a", "t").commit
    ws.commit("feature", "b", "t")
    before = full_state(db(ws, "main"))
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    assert [(c.kind, c.columns) for c in exc.value.conflicts] == [("duplicate value", ("email",))]
    assert "rows [21, 22]" in exc.value.conflicts[0].detail
    _assert_nothing_published(ws, head, before)


def test_a_check_broken_only_by_the_combination_of_both_sides(ws):
    run(db(ws, "main"), "UPDATE staff SET role = 'x' WHERE id = 3")
    run(db(ws, "feature"), "UPDATE staff SET city = 'x' WHERE id = 3")       # each side alone is valid
    head = ws.commit("main", "a", "t").commit
    ws.commit("feature", "b", "t")
    before = full_state(db(ws, "main"))
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    assert [c.kind for c in exc.value.conflicts] == ["check failed"] and "rows [3]" in exc.value.conflicts[0].detail
    _assert_nothing_published(ws, head, before)


def test_constraints_only_postgres_can_check_are_still_caught(ws):
    run(db(ws, "main"), "INSERT INTO staff (name, email) VALUES ('Dee', 'DEE@x')")
    run(db(ws, "feature"), "INSERT INTO staff (name, email) VALUES ('dee', 'dee@x')")   # differ only in case
    head = ws.commit("main", "a", "t").commit
    ws.commit("feature", "b", "t")
    before = full_state(db(ws, "main"))
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    assert [c.kind for c in exc.value.conflicts] == ["constraint"]
    assert "staff_email_ci" in exc.value.conflicts[0].detail
    _assert_nothing_published(ws, head, before)


def test_dry_run_reports_and_publishes_nothing(ws):
    run(db(ws, "main"), "UPDATE staff SET name = 'm' WHERE id = 4")
    run(db(ws, "feature"), "UPDATE staff SET name = 'f' WHERE id = 4; INSERT INTO staff (name) VALUES ('new')")
    head = ws.commit("main", "a", "t").commit
    ws.commit("feature", "b", "t")
    before = full_state(db(ws, "main"))
    r = merge_into(ws, "main", "feature", author="t", dry_run=True)
    assert r.kind == "dry run" and [c.kind for c in r.conflicts] == ["modify/modify"]
    _assert_nothing_published(ws, head, before)
    r = merge_into(ws, "main", "feature", author="t", dry_run=True, prefer="theirs")
    assert r.kind == "dry run" and r.conflicts == [] and "nothing was published" in r.note
    _assert_nothing_published(ws, head, before)


def test_preconditions(ws):
    run(db(ws, "feature"), "UPDATE staff SET name = 'f' WHERE id = 5")
    ws.commit("feature", "f", "t")
    run(db(ws, "main"), "UPDATE staff SET name = 'dirty' WHERE id = 6")
    with pytest.raises(RepositoryError, match="uncommitted"):
        merge_into(ws, "main", "feature", author="t")


def test_a_failed_database_update_after_publishing_is_finished_by_update(ws, monkeypatch):
    run(db(ws, "main"), "UPDATE staff SET name = 'm' WHERE id = 7")
    run(db(ws, "feature"), "UPDATE staff SET name = 'f' WHERE id = 8")
    old = ws.commit("main", "a", "t").commit
    ws.commit("feature", "b", "t")
    real = ws.reset_to

    def broken(*a, **k):
        raise RepositoryError("simulated: database busy")
    monkeypatch.setattr(ws, "reset_to", broken)
    r = merge_into(ws, "main", "feature", author="t")
    assert r.kind == "merge" and not r.worktree_updated and "pgv update" in r.note
    assert ws.repo.head("main") == r.commit and ws.worktree("main").base_commit == old   # stale, not wrong
    with pytest.raises(Exception):
        ws.commit("main", "would undo the merge", "t", allow_empty=True)
    monkeypatch.setattr(ws, "reset_to", real)
    assert "updated main" in ws.update("main")
    with connect(db(ws, "main")) as c:
        assert c.execute("SELECT name FROM staff WHERE id IN (7, 8) ORDER BY id").fetchall() == [("m",), ("f",)]
