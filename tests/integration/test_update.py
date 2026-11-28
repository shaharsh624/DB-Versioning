"""In-place reset of a working database and `update` (Phase 3 step A)."""
from __future__ import annotations

import psycopg
import pytest

from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.reset import reset_database
from pgv.core.worktrees import Workspace
from pgv.errors import RepositoryError
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from tests.integration.oracle import full_state

SCHEMA = """
CREATE TABLE dept (id serial PRIMARY KEY, name text NOT NULL, head_id int);
CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL, dept_id int REFERENCES dept, boss_id int REFERENCES staff);
ALTER TABLE dept ADD CONSTRAINT dept_head_fk FOREIGN KEY (head_id) REFERENCES staff;          -- a cycle
INSERT INTO dept (name) VALUES ('R&D'), ('Ops');
INSERT INTO staff (name, dept_id, boss_id) VALUES ('Ann', 1, NULL), ('Bo', 1, 1), ('Cy', 2, 1);
UPDATE dept SET head_id = id;
INSERT INTO staff (name, dept_id, boss_id) SELECT 'p' || i, 1 + i % 2, 1 FROM generate_series(1, 400) i;
GRANT SELECT ON staff TO PUBLIC;
"""


def run(dsn: str, statement: str) -> None:
    with connect(dsn) as c:
        c.execute(statement)
        c.commit()


@pytest.fixture
def setup(create_database, databases, tmp_path):
    source = create_database("pgv_upd")
    run(source, SCHEMA)
    repo = Repository.init(MetadataStore(create_database("pgv_upd_meta")), LocalObjectStore(tmp_path / "o"),
                           "upd", source)[0]
    ws = Workspace(repo, source)
    c1 = ws.commit("main", "base", "t").commit
    return ws, source, databases, c1


def move_main_elsewhere(ws, databases, source, change: str) -> str:
    """Another copy of the database commits onto main (the single-database API), so the
    working database of main becomes stale."""
    other = databases.clone(source)
    run(other, change)
    return ws.repo.commit(other, "elsewhere", "someone", "main").commit


def restored_state(ws, commit, create_database):
    target = create_database("pgv_upd_view")
    ws.repo.restore(commit, target)
    return full_state(target)


def test_update_fast_forwards_by_reloading_and_keeps_grants(setup, create_database):
    ws, source, databases, c1 = setup
    c2 = move_main_elsewhere(ws, databases, source, "UPDATE staff SET name = 'Ann2' WHERE id = 1;"
                                                    "DELETE FROM staff WHERE id = 300; INSERT INTO dept (name) VALUES ('New')")
    msg = ws.update("main")
    assert "reload" in msg and ws.worktree("main").base_commit == c2
    assert full_state(source) == restored_state(ws, c2, create_database)
    with connect(source) as c:
        assert c.execute("SELECT relacl IS NOT NULL FROM pg_class WHERE relname = 'staff'").fetchone()[0]
    run(source, "UPDATE staff SET name = 'after update' WHERE id = 2")
    assert ws.commit("main", "next", "t").parent == c2                  # committing works again
    assert ws.update("main") == "main is up to date"


def test_update_rebuilds_when_the_schema_changed(setup, create_database):
    ws, source, databases, c1 = setup
    c2 = move_main_elsewhere(ws, databases, source, """
        CREATE TYPE mood AS ENUM ('ok'); CREATE SEQUENCE extra START 7;
        ALTER TABLE staff ADD COLUMN m mood DEFAULT 'ok', DROP COLUMN boss_id;
        CREATE TABLE extra_t (id int PRIMARY KEY)""")
    assert "rebuild" in ws.update("main")
    assert full_state(source) == restored_state(ws, c2, create_database)


def test_update_refuses_uncommitted_work_and_diverged_history(setup, create_database):
    ws, source, databases, c1 = setup
    move_main_elsewhere(ws, databases, source, "UPDATE staff SET name = 'x' WHERE id = 3")
    run(source, "DELETE FROM staff WHERE id = 5")                         # uncommitted
    with pytest.raises(RepositoryError, match="uncommitted changes"):
        ws.update("main")
    with connect(source) as c:
        assert c.execute("SELECT count(*) FROM staff WHERE id = 5").fetchone()[0] == 0   # untouched
    # make main point at an unrelated history: not a fast-forward
    stranger = create_database("pgv_upd_other")
    run(stranger, "CREATE TABLE t (id int PRIMARY KEY)")
    x = ws.repo.commit(stranger, "unrelated", "t", "unrelated").commit
    with psycopg.connect(ws.repo.meta._dsn) as c:
        c.execute("UPDATE pgv_meta.refs SET commit_id = %s WHERE name = 'main'", (x,))
        c.commit()
    with pytest.raises(RepositoryError, match="diverged"):
        ws.update("main")


def test_interrupted_update_is_finished_by_running_it_again(setup, monkeypatch):
    ws, source, databases, c1 = setup
    c2 = move_main_elsewhere(ws, databases, source, "UPDATE staff SET name = 'y' WHERE id = 4")
    real = ws.repo.meta.set_worktree_base

    def lost(*a, **k):
        raise psycopg.OperationalError("simulated: metadata database unreachable")
    monkeypatch.setattr(ws.repo.meta, "set_worktree_base", lost)
    with pytest.raises(psycopg.OperationalError):
        ws.update("main")                                                  # data reloaded, base not recorded
    monkeypatch.setattr(ws.repo.meta, "set_worktree_base", real)
    assert "recorded it as the base" in ws.update("main")
    assert ws.worktree("main").base_commit == c2


def test_a_busy_database_fails_fast_and_is_unchanged(setup):
    ws, source, databases, c1 = setup
    c2 = move_main_elsewhere(ws, databases, source, "UPDATE staff SET name = 'z' WHERE id = 6")
    before = full_state(source)
    with psycopg.connect(source) as holder:
        holder.execute("LOCK TABLE staff IN ACCESS SHARE MODE")         # an open transaction reading staff
        with connect(source) as conn, pytest.raises(RepositoryError, match="busy"):
            reset_database(ws.repo.store, c2, conn, lock_timeout="300ms")
        holder.rollback()
    assert full_state(source) == before


def test_rebuild_refuses_when_objects_outside_the_schema_depend_on_it(setup):
    ws, source, databases, c1 = setup
    c2 = move_main_elsewhere(ws, databases, source, "ALTER TABLE staff ADD COLUMN extra int")
    run(source, "CREATE SCHEMA reports; CREATE VIEW reports.v AS SELECT name FROM public.staff")
    before = full_state(source)
    with connect(source) as conn, pytest.raises(RepositoryError, match="depend on its tables"):
        reset_database(ws.repo.store, c2, conn)
    assert full_state(source) == before
