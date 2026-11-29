"""Merging schema objects and updating working databases that hold them (Phase 4c, decision 49)."""
from __future__ import annotations

from decimal import Decimal

import psycopg
import pytest

from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.worktrees import Workspace, database_name_for
from pgv.merge.merger import MergeConflictsError, merge_into
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import full_state
from tests.integration.test_objects import OBJECTS, PROBES, answers
from tests.integration.test_snapshot_restore import run


@pytest.fixture
def ws(create_database, databases, tmp_path):
    source = create_database("pgv_om")
    run(source, OBJECTS)
    repo = Repository.init(MetadataStore(create_database("pgv_om_meta")), LocalObjectStore(tmp_path / "o"),
                           "om", source)[0]
    databases.created.append(database_name_for("om", "feature"))
    w = Workspace(repo, source)
    w.commit("main", "base", "t")
    w.checkout("feature", create=True, from_ref="main")
    yield w
    with psycopg.connect(ADMIN_DSN) as c:
        left = [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'om\\_merge\\_%'")]
    for name in left:
        w._drop(name)


def db(ws, branch):
    return ws.dsn(ws.worktree(branch))


def one(dsn, q):
    with connect(dsn) as c:
        return c.execute(q).fetchone()


def test_a_view_change_and_a_function_change_merge(ws, create_database):
    run(db(ws, "main"), "CREATE OR REPLACE VIEW cheap AS SELECT id, name, price, gross FROM product WHERE price < 30")
    run(db(ws, "feature"), "CREATE OR REPLACE FUNCTION with_tax(p numeric) RETURNS numeric LANGUAGE sql IMMUTABLE "
                           "AS $$ SELECT round(p * 1.30, 2) $$;"
                           "INSERT INTO product (name, price) VALUES ('feat', 4)")      # the triggers fire here
    ws.commit("main", "view", "t")
    ws.commit("feature", "function", "t")
    audit_on_feature = one(db(ws, "feature"), "SELECT count(*) FROM audit")
    r = merge_into(ws, "main", "feature", author="t")
    assert r.kind == "merge" and r.worktree_updated, r.note        # the working database was REBUILT
    m = db(ws, "main")
    assert one(m, "SELECT with_tax(10), (SELECT count(*) FROM cheap)") == (13, 31)      # theirs' function, ours' view
    assert one(m, "SELECT gross FROM product WHERE name = 'feat'") == (Decimal("5.20"),)  # 4 * 1.30: feature's trigger already used its new function
    assert one(m, "SELECT count(*) FROM audit") == audit_on_feature                # no trigger fired on rebuild
    target = create_database("pgv_om_view")
    ws.repo.restore(r.commit, target)
    assert full_state(target) == full_state(m) and answers(target, PROBES) == answers(m, PROBES)
    assert ws.status("main").clean


def test_the_same_view_changed_differently_is_a_conflict(ws):
    run(db(ws, "main"), "CREATE OR REPLACE VIEW cheap AS SELECT id, name, price, gross FROM product WHERE price < 30")
    run(db(ws, "feature"), "CREATE OR REPLACE VIEW cheap AS SELECT id, name, price, gross FROM product WHERE price < 5")
    head = ws.commit("main", "a", "t").commit
    ws.commit("feature", "b", "t")
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    assert [(c.what, c.name) for c in exc.value.conflicts] == [("view", "cheap")]
    assert ws.repo.head("main") == head


def test_an_object_needing_something_the_other_side_removed_is_a_conflict(ws):
    run(db(ws, "main"), "CREATE TRIGGER d_shout BEFORE UPDATE ON product FOR EACH ROW EXECUTE FUNCTION shout()")
    run(db(ws, "feature"), "DROP TRIGGER c_shout ON product; DROP FUNCTION shout()")
    ws.commit("main", "a", "t")
    ws.commit("feature", "b", "t")
    with pytest.raises(MergeConflictsError) as exc:
        merge_into(ws, "main", "feature", author="t")
    assert [(c.what, c.name) for c in exc.value.conflicts] == [("trigger", "product.d_shout")]
    assert "function shout()" in exc.value.conflicts[0].detail


def test_reloading_a_working_database_does_not_fire_triggers(ws):
    run(db(ws, "feature"), "INSERT INTO product (name, price) SELECT 'f' || i, i FROM generate_series(1, 5) i")
    ws.commit("feature", "rows", "t")
    expected = full_state(db(ws, "feature"))
    r = merge_into(ws, "main", "feature", author="t")              # fast-forward: data-only RELOAD of main
    assert r.kind == "fast-forward" and r.worktree_updated, r.note
    assert full_state(db(ws, "main")) == expected                  # same audit rows: no trigger fired on reload
    m = db(ws, "main")
    assert answers(m, PROBES[3:7]) == answers(db(ws, "feature"), PROBES[3:7])     # triggers, policy, RLS are back
    assert one(m, "SELECT n FROM totals") == one(db(ws, "feature"), "SELECT count(*) FROM cheap")   # refreshed
