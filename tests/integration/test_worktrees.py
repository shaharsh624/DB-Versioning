"""Working databases, the base-commit rule and branches (Phase 2 step B)."""
from __future__ import annotations

import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.worktrees import Workspace, WorktreeMismatchError, database_name_for
from pgv.errors import BranchMovedError, RepositoryError
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import data_fingerprint

import psycopg


@pytest.fixture
def setup(create_database, databases, tmp_path):
    source = create_database("pgv_wt")
    with connect(source) as c:
        c.execute("CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL);"
                  "INSERT INTO staff (name) SELECT 'p' || i FROM generate_series(1, 300) i")
        c.commit()
    meta = MetadataStore(create_database("pgv_wt_meta"))
    repo = Repository.init(meta, LocalObjectStore(tmp_path / "objects"), "wt", source)[0]
    ws = Workspace(repo, source)
    original = ws._create_worktree

    def tracked(branch, head, database):              # make the test fixture drop pgv-created databases too
        w = original(branch, head, database)
        databases.created.append(w.database)
        return w
    ws._create_worktree = tracked
    return ws, source, databases


def run(dsn: str, statement: str) -> None:
    with connect(dsn) as c:
        c.execute(statement)
        c.commit()


def db_exists(name: str) -> bool:
    with psycopg.connect(ADMIN_DSN) as c:
        return c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone() is not None


def test_init_registers_the_database_as_worktree_main(setup):
    ws, source, _ = setup
    w = ws.worktree("main")
    assert w.base_commit is None and not w.created_by_pgv
    assert w.database == conninfo_to_dict(source)["dbname"]
    c1 = ws.commit("main", "first", "me").commit
    assert ws.worktree("main").base_commit == c1          # the base moved with the commit, atomically


def test_checkout_creates_an_isolated_database_per_branch(setup):
    ws, source, _ = setup
    c1 = ws.commit("main", "first", "me").commit
    feature, created = ws.checkout("feature", create=True, from_ref="main")
    assert created and feature.created_by_pgv and feature.base_commit == c1
    fdsn = ws.dsn(feature)
    assert data_fingerprint(fdsn) == data_fingerprint(source)

    run(fdsn, "INSERT INTO staff (name) VALUES ('only on feature')")
    run(source, "UPDATE staff SET name = 'only on main' WHERE id = 1")
    with connect(source) as c:
        assert c.execute("SELECT count(*) FROM staff WHERE name = 'only on feature'").fetchone()[0] == 0
    with connect(fdsn) as c:
        assert c.execute("SELECT count(*) FROM staff WHERE name = 'only on main'").fetchone()[0] == 0

    f1 = ws.commit("feature", "feature work", "me")
    m2 = ws.commit("main", "main work", "me")
    assert f1.parent == c1 and m2.parent == c1
    assert ws.repo.head("feature") == f1.commit and ws.repo.head("main") == m2.commit
    assert [h for h, _ in ws.repo.log("feature")] == [f1.commit, c1]

    again, created = ws.checkout("feature")
    assert not created and again.database == feature.database
    assert ws.status("feature").clean and ws.status("main").clean


def test_a_stale_working_database_cannot_overwrite_newer_commits(setup):
    """The lost update of PHASE2_SPEC section 0."""
    ws, source, databases = setup
    c1 = ws.commit("main", "first", "me").commit
    other = databases.clone(source)                          # a second copy of the same content
    run(other, "INSERT INTO staff (name) VALUES ('row r')")
    c2 = ws.repo.commit(other, "adds r", "someone else", "main").commit   # main moves to C2 elsewhere
    run(source, "UPDATE staff SET name = 'x' WHERE id = 2")
    with pytest.raises(BranchMovedError, match="would undo the newer commits"):
        ws.commit("main", "would drop row r", "me")
    assert ws.repo.head("main") == c2 and ws.worktree("main").base_commit == c1
    assert ws.repo.meta.commit_ids(ws.repo.id) == {c1, c2}


def test_a_recreated_database_is_not_mistaken_for_the_worktree(setup):
    ws, source, _ = setup
    ws.commit("main", "first", "me")
    feature, _ = ws.checkout("feature", create=True, from_ref="main")
    with psycopg.connect(ADMIN_DSN, autocommit=True) as c:
        c.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(feature.database)))
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(feature.database)))
    with pytest.raises(WorktreeMismatchError, match="dropped and re-created"):
        ws.commit("feature", "into the wrong database", "me")
    with pytest.raises(WorktreeMismatchError):
        ws.checkout("feature")


def test_remove_protects_uncommitted_work_and_foreign_databases(setup):
    ws, source, _ = setup
    ws.commit("main", "first", "me")
    feature, _ = ws.checkout("feature", create=True, from_ref="main")
    run(ws.dsn(feature), "DELETE FROM staff WHERE id = 5")
    with pytest.raises(RepositoryError, match="uncommitted changes"):
        ws.remove("feature")
    with pytest.raises(RepositoryError, match="current working database"):
        ws.remove("feature", current="feature")
    assert "dropped database" in ws.remove("feature", force=True)
    assert not db_exists(feature.database) and "feature" not in ws.worktrees()

    done = ws.remove("main", force=True)                     # the user's own database: never dropped
    assert "kept" in done and db_exists(conninfo_to_dict(source)["dbname"])
    readopted = ws.adopt("main", source)                     # and it can be registered again
    assert readopted.base_commit == ws.repo.head("main")


def test_branch_rules(setup):
    ws, source, _ = setup
    c1 = ws.commit("main", "first", "me").commit
    assert ws.create_branch("release", "main") == c1
    with pytest.raises(RepositoryError, match="already exists"):
        ws.create_branch("release", "main")
    for bad in ("", "has space", "a..b", "tab\there", "x" * 201):
        with pytest.raises(RepositoryError, match="invalid branch name"):
            ws.create_branch(bad, "main")
    ws.delete_branch("release")                              # its commit is still on main: fine
    assert "release" not in {b.name for b in ws.branches()}

    feature, _ = ws.checkout("feature", create=True, from_ref="main")
    run(ws.dsn(feature), "INSERT INTO staff (name) VALUES ('f')")
    ws.commit("feature", "unique work", "me")
    with pytest.raises(RepositoryError, match="still has a working database"):
        ws.delete_branch("feature")
    ws.remove("feature", force=True)
    with pytest.raises(RepositoryError, match="unreachable"):
        ws.delete_branch("feature")
    ws.delete_branch("feature", force=True)
    assert {b.name: (b.worktree is not None) for b in ws.branches()} == {"main": True}


def test_failed_checkout_leaves_no_database_and_no_branch(setup, monkeypatch):
    ws, source, databases = setup
    ws.commit("main", "first", "me")
    name = database_name_for("wt", "broken")
    databases.created.append(name)        # cleanup even if a planted bug leaves the database behind

    def boom(*a, **k):
        raise RuntimeError("simulated restore failure")
    monkeypatch.setattr(ws.repo, "restore", boom)
    with pytest.raises(RuntimeError):
        ws.checkout("broken", create=True, from_ref="main")
    assert not db_exists(name)
    assert ws.repo.head("broken") is None and "broken" not in ws.worktrees()


def test_database_names(setup):
    ws, source, _ = setup
    assert database_name_for("My Repo", "feature/Login-Page") == "my_repo_feature_login_page"
    assert len(database_name_for("r" * 50, "b" * 50)) == 63
    taken = conninfo_to_dict(source)["dbname"]
    assert ws._free_name(taken) == f"{taken}_2"
