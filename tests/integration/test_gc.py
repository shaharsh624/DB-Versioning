"""Garbage collection (Phase 4a, decision 38)."""
from __future__ import annotations

import os
import time
from datetime import timedelta

import pytest

from pgv.core.gc import collect_garbage
from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.worktrees import Workspace, database_name_for
from pgv.errors import RepositoryError
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from tests.integration.oracle import full_state

NOW = timedelta(0)


def run(dsn: str, statement: str) -> None:
    with connect(dsn) as c:
        c.execute(statement)
        c.commit()


@pytest.fixture
def ws(create_database, databases, tmp_path):
    source = create_database("pgv_gc")
    run(source, "CREATE TABLE t (id serial PRIMARY KEY, v text, pad text);"
                "INSERT INTO t (v, pad) SELECT 'v' || i, repeat('x', 100) FROM generate_series(1, 2000) i")
    repo = Repository.init(MetadataStore(create_database("pgv_gc_meta")), LocalObjectStore(tmp_path / "o"),
                           "gc", source)[0]
    databases.created.append(database_name_for("gc", "doomed"))
    return Workspace(repo, source)


def files(store) -> set[str]:
    return {h for h, _, _ in store.iter_objects()}


def make_garbage(ws, create_database):
    """Two kinds of garbage: a crashed commit's objects, and a force-deleted branch's commits."""
    main = ws.dsn(ws.worktree("main"))
    c1 = ws.commit("main", "one", "t").commit
    state1 = full_state(main)
    run(main, "UPDATE t SET v = 'crash' WHERE id <= 30")

    def crash():
        raise RuntimeError("simulated crash before publishing")
    with pytest.raises(RuntimeError):
        ws.commit("main", "never published", "t", _before_publish=crash)
    run(main, "UPDATE t SET v = 'two' WHERE id = 1")
    c2 = ws.commit("main", "two", "t").commit
    state2 = full_state(main)
    doomed, _ = ws.checkout("doomed", create=True, from_ref="main")
    run(ws.dsn(doomed), "UPDATE t SET v = 'doomed' WHERE id BETWEEN 500 AND 900")
    d1 = ws.commit("doomed", "will be deleted", "t").commit
    ws.remove("doomed", force=True)
    ws.delete_branch("doomed", force=True)
    return {c1: state1, c2: state2}, d1


def test_report_only_changes_nothing(ws, create_database):
    make_garbage(ws, create_database)
    before = files(ws.repo.store)
    r = collect_garbage(ws.repo, grace=NOW)
    assert not r.applied and r.unreachable_objects > 0 and r.deleted_objects == 0
    assert files(ws.repo.store) == before


def test_apply_deletes_exactly_the_unreachable_and_history_stays_whole(ws, create_database):
    states, doomed = make_garbage(ws, create_database)
    report = collect_garbage(ws.repo, grace=NOW)
    r = collect_garbage(ws.repo, apply=True, grace=NOW)
    assert r.deleted_objects == report.unreachable_objects > 0 and r.missing_objects == []
    assert doomed in report.unreachable_commits and not ws.repo.store.exists(doomed)
    for commit, state in states.items():                      # independent check: restore + fingerprint
        target = create_database("pgv_gc_view")
        ws.repo.restore(commit, target)
        assert full_state(target) == state
        assert ws.repo.verify(commit).ok
    again = collect_garbage(ws.repo, apply=True, grace=NOW)
    assert again.unreachable_objects == 0


def test_grace_period_keeps_recently_used_objects_and_reuse_refreshes_it(ws, create_database):
    make_garbage(ws, create_database)
    r = collect_garbage(ws.repo, apply=True)                   # default grace 24 h: all garbage is too new
    assert r.deleted_objects == 0 and r.kept_recent == r.unreachable_objects > 0
    # an object reused by a new commit counts as fresh even if its file was old
    store = ws.repo.store
    old = time.time() - 3 * 24 * 3600
    for h, _, _ in store.iter_objects():
        os.utime(store.path_for(h), (old, old))
    run(ws.dsn(ws.worktree("main")), "UPDATE t SET v = 'three' WHERE id = 2")
    c3 = ws.commit("main", "three", "t").commit
    recent = {h for h, _, m in store.iter_objects() if m > old + 1}
    from pgv.core.diff import commit_side
    used = {c.hash for c in commit_side(store, c3).manifest.tables["public.t"].chunks}
    assert c3 in recent and used <= recent                     # every chunk it reuses, unchanged ones too


def test_gc_never_deletes_objects_of_a_commit_in_progress(ws, create_database):
    main = ws.dsn(ws.worktree("main"))
    ws.commit("main", "one", "t")
    run(main, "UPDATE t SET v = 'in flight' WHERE id <= 600")
    outcome = {}

    def gc_meanwhile():
        try:
            collect_garbage(ws.repo, apply=True, grace=NOW, wait="1s")
        except RepositoryError as exc:
            outcome["gc"] = str(exc)
    r = ws.commit("main", "two", "t", _before_publish=gc_meanwhile)   # its new chunks are not published yet
    assert "writing objects" in outcome["gc"]
    assert ws.repo.verify(r.commit).ok                                 # nothing it needed was deleted
