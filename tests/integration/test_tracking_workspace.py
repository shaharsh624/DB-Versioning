"""Identity tracking with working databases, checkout and merge (Phase 4d acceptance)."""
from __future__ import annotations

import psycopg
import pytest

from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.worktrees import Workspace, database_name_for
from pgv.errors import RepositoryError
from pgv.merge.merger import MergeConflictsError, merge_into
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import full_state
from tests.integration.test_snapshot_restore import run

SCHEMA = """
CREATE TABLE staff (id int PRIMARY KEY, name text NOT NULL, city text);
CREATE TABLE assignment (id serial PRIMARY KEY, staff_id int REFERENCES staff ON UPDATE CASCADE, note text);
INSERT INTO staff SELECT i, 's' || i, NULL FROM generate_series(1, 50) i;
INSERT INTO assignment (staff_id, note) SELECT 1 + i % 50, 'a' || i FROM generate_series(1, 100) i;
"""


def make_ws(create_database, databases, tmp_path, name):
    source = create_database(f"pgv_{name}")
    run(source, SCHEMA)
    repo = Repository.init(MetadataStore(create_database(f"pgv_{name}_meta")), LocalObjectStore(tmp_path / "o"),
                           name, source)[0]
    databases.created.append(database_name_for(name, "feature"))
    w = Workspace(repo, source)
    w.commit("main", "base", "t")
    return w


@pytest.fixture
def ws(create_database, databases, tmp_path):
    w = make_ws(create_database, databases, tmp_path, "tw")
    yield w
    with psycopg.connect(ADMIN_DSN) as c:
        left = [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'tw\\_merge\\_%'")]
    for name in left:
        w._drop(name)


def db(ws, branch):
    return ws.dsn(ws.worktree(branch))


def one(dsn, q):
    with connect(dsn) as c:
        return c.execute(q).fetchone()


def scenario(ws):
    """feature changes staff 5's KEY to 1000 (the cascade follows); main edits staff 5 and points a
    new assignment at it."""
    ws.checkout("feature", create=True, from_ref="main")
    run(db(ws, "feature"), "UPDATE staff SET id = 1000 WHERE id = 5")
    run(db(ws, "main"), "UPDATE staff SET city = 'Pune' WHERE id = 5;"
                        "INSERT INTO assignment (staff_id, note) VALUES (5, 'from main')")
    ws.commit("feature", "renumber", "t")
    ws.commit("main", "edit", "t")


def test_a_key_change_keeps_the_identity_and_the_merge_follows_it(ws, create_database):
    ws.track_enable()
    scenario(ws)
    r = merge_into(ws, "main", "feature", author="t")
    assert r.kind == "merge" and r.worktree_updated, r.note
    m = db(ws, "main")
    # ONE record: theirs' new key, ours' edit; and ours' new assignment follows it to 1000
    assert one(m, "SELECT id, name, city FROM staff WHERE name = 's5'") == (1000, "s5", "Pune")
    assert one(m, "SELECT count(*) FROM staff WHERE id = 5") == (0,)
    assert one(m, "SELECT staff_id FROM assignment WHERE note = 'from main'") == (1000,)
    assert one(m, "SELECT count(*) FROM assignment WHERE staff_id = 1000") == (3,)      # 2 cascaded + 1 new
    target = create_database("pgv_tw_view")
    ws.repo.restore(r.commit, target)
    assert full_state(target) == full_state(m)
    with connect(m) as c:                    # the reset after the merge did not log its own writes
        assert c.execute("SELECT count(*), (SELECT base_commit FROM pgv_track.state) FROM pgv_track.changes"
                         ).fetchone() == (0, r.commit)


def test_without_tracking_the_same_work_is_a_conflict(create_database, databases, tmp_path):
    w = make_ws(create_database, databases, tmp_path, "tc")
    scenario(w)
    with pytest.raises(MergeConflictsError) as exc:   # comparison saw: theirs deleted 5, ours modified it
        merge_into(w, "main", "feature", author="t")
    assert "delete/modify" in [c.kind for c in exc.value.conflicts]


def test_checkout_installs_the_tracker_and_disable_removes_it_everywhere(ws):
    ws.track_enable()
    ws.checkout("feature", create=True, from_ref="main")              # created AFTER enable
    on, per = ws.track_status()
    assert on and per == {"feature": 0, "main": 0}
    run(db(ws, "feature"), "DELETE FROM assignment WHERE id = 1; INSERT INTO assignment (id, staff_id) VALUES (1, 2)")
    assert ws.track_status()[1]["feature"] == 2
    assert sorted(ws.track_disable()) == ["feature", "main"]
    for b in ("main", "feature"):
        assert one(db(ws, b), "SELECT to_regnamespace('pgv_track')") == (None,)
        assert one(db(ws, b), "SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal") == (0,)
    assert ws.track_status() == (False, {"feature": None, "main": None})


def test_enable_refuses_uncommitted_changes_and_changes_nothing(ws):
    run(db(ws, "main"), "UPDATE staff SET name = 'dirty' WHERE id = 1")
    with pytest.raises(RepositoryError, match="uncommitted changes"):
        ws.track_enable()
    assert ws.track_status() == (False, {"main": None})


def test_update_resets_do_not_log_and_restart_the_log(ws):
    ws.track_enable()
    ws.checkout("feature", create=True, from_ref="main")
    run(db(ws, "main"), "INSERT INTO staff VALUES (77, 'new', NULL)")
    c1 = ws.commit("main", "add", "t").commit
    seq = "SELECT last_value FROM pgv_track.changes_seq_seq"
    before = one(db(ws, "feature"), seq)
    merge_into(ws, "feature", "main", author="t")                       # fast-forward: RELOAD of feature
    with connect(db(ws, "feature")) as c:
        assert c.execute("SELECT count(*), (SELECT base_commit FROM pgv_track.state) FROM pgv_track.changes"
                         ).fetchone() == (0, c1)
    # not even written and deleted again: reloading 150 rows wrote no log rows at all
    assert one(db(ws, "feature"), seq) == before


def test_a_key_changed_differently_on_both_branches_is_a_conflict(ws):
    ws.track_enable()
    ws.checkout("feature", create=True, from_ref="main")
    run(db(ws, "feature"), "UPDATE staff SET id = 1000 WHERE id = 5")
    run(db(ws, "main"), "UPDATE staff SET id = 2000 WHERE id = 5")
    ws.commit("feature", "a", "t")
    head = ws.commit("main", "b", "t").commit
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    [c] = exc.value.conflicts
    assert (c.kind, c.ours_key, c.theirs_key) == ("modify/modify", 2000, 1000) and "key was changed" in c.detail
    assert ws.repo.head("main") == head
