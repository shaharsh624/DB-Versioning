"""Resolving conflicts on merge requests (Phase 5e, decision 66), against real PostgreSQL."""
from __future__ import annotations

import pytest

from pgv.core import remote as rm
from pgv.core.restorer import load_commit
from pgv.core.worktrees import Workspace
from pgv.merge.merger import merge_heads
from pgv.merge.three_way import Resolution
from pgv.postgres.connection import connect
from tests.conftest import ADMIN_DSN
from tests.integration.server_world import developer, make_server
from tests.integration.test_snapshot_restore import run

URL = "http://testserver/api/v1/repos/shop"
TYPED = "Bergen, typed by a person"
SCHEMA = """
CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL, city text, age int CHECK (age >= 0));
INSERT INTO staff (name, age) SELECT 's' || i, 30 FROM generate_series(1, 50) i;
"""


@pytest.fixture
def world(create_database, tmp_path, monkeypatch):
    w = make_server(create_database, tmp_path, monkeypatch, scratch=True, users=[
        ("alice", {"shop": ("write", True)}), ("carl", {"shop": ("write", False)}), ("dana", {"shop": ("read", False)})])
    w.as_user("alice")
    repo, ws, source = developer(create_database, tmp_path, "dev", SCHEMA, URL)
    rm.push(repo, "origin", "main")
    repo.meta.create_branch(repo.id, "feature", repo.head("main"))
    run(source, "UPDATE staff SET city = 'Pune', age = 41 WHERE id = 3")
    repo.commit(source, "feature", "dev", branch="feature")
    run(source, "UPDATE staff SET city = 'Oslo', age = 42 WHERE id = 3")
    repo.commit(source, "main", "dev", branch="main")
    rm.push(repo, "origin", "feature")
    rm.push(repo, "origin", "main")
    w.dev = repo
    r = w.post("alice", "/api/v1/repos/shop/merge-requests", json={"source": "feature", "target": "main", "title": "t"})
    w.mr = r.json()["id"]
    w.base = f"/api/v1/repos/shop/merge-requests/{w.mr}"
    return w


def the_conflict(world):
    c = world.get("alice", f"{world.base}/conflicts").json()["conflicts"]
    assert len(c) == 1 and c[0]["kind"] == "modify/modify" and c[0]["choices"] == ["ours", "theirs", "edit"]
    return c[0]


def test_resolving_by_typed_values_then_merging(world):
    c = the_conflict(world)
    r = world.client.put(f"{world.base}/resolutions", headers=world.headers("alice"),
                         json={"table": c["table"], "record": c["record"], "choice": "edit",
                               "values": {"city": TYPED, "age": "43"}})
    assert r.status_code == 200, r.text
    s = world.get("alice", world.base).json()
    assert not s["can_merge"]                                        # the preview is stale after a resolution
    world.post("alice", f"{world.base}/preview")
    assert world.get("alice", world.base).json()["can_merge"]
    # changing a resolution after a CLEAN preview: the merge must be what was previewed, so preview again
    world.client.put(f"{world.base}/resolutions", headers=world.headers("alice"),
                     json={"table": c["table"], "record": c["record"], "choice": "edit",
                           "values": {"city": TYPED, "age": "43"}})
    assert not world.get("alice", world.base).json()["can_merge"]
    world.post("alice", f"{world.base}/preview")
    assert world.post("alice", f"{world.base}/merge").status_code == 202
    s = world.get("alice", world.base).json()
    assert s["state"] == "merged"
    store = world.app.state.pgv.store
    manifest = load_commit(store, s["merged_commit"]).manifest
    # the same resolutions through the engine `pgv merge --resolutions` uses: the same content
    server_meta = world.app.state.pgv.meta
    shop = server_meta.get_repository("shop")
    target_before = load_commit(store, s["merged_commit"]).commit.parents[0]
    source_head = load_commit(store, s["merged_commit"]).commit.parents[1]
    local = merge_heads(world.dev, Workspace(world.dev, ADMIN_DSN), "main", target_before, source_head,
                        source_label="feature", author="dev", resolutions={
                            (c["table"], c["record"]): Resolution("edit", {"city": TYPED, "age": "43"})})
    assert load_commit(world.dev.store, local.commit).manifest == manifest
    assert shop is not None


def test_typed_values_are_sealed_and_shown_only_with_view_data(world):
    c = the_conflict(world)
    world.client.put(f"{world.base}/resolutions", headers=world.headers("alice"),
                     json={"table": c["table"], "record": c["record"], "choice": "edit",
                           "values": {"city": TYPED, "age": "43"}})
    with connect(world.app.state.pgv.meta._dsn) as conn:
        dump = " ".join(r[0] for r in conn.execute("SELECT row_to_json(x)::text FROM pgv_meta.mr_resolutions x"))
    assert TYPED not in dump and "e1:" in dump                       # sealed with the server's key
    assert world.get("alice", f"{world.base}/resolutions").json()[0]["values"]["city"] == TYPED
    hidden = world.get("dana", f"{world.base}/resolutions")
    assert "values" not in hidden.json()[0] and TYPED not in hidden.text
    refused = world.client.put(f"{world.base}/resolutions", headers=world.headers("carl"),
                               json={"table": c["table"], "record": c["record"], "choice": "edit",
                                     "values": {"city": "x", "age": "1"}})
    assert refused.status_code == 403                                # typing values needs view_data
    ok = world.client.put(f"{world.base}/resolutions", headers=world.headers("carl"),
                          json={"table": c["table"], "record": c["record"], "choice": "theirs"})
    assert ok.status_code == 200                                     # choosing a side does not


def test_an_edit_that_breaks_a_check_blocks_the_merge(world):
    c = the_conflict(world)
    world.client.put(f"{world.base}/resolutions", headers=world.headers("alice"),
                     json={"table": c["table"], "record": c["record"], "choice": "edit",
                           "values": {"city": "x", "age": "-1"}})
    world.post("alice", f"{world.base}/preview")
    s = world.get("alice", world.base).json()
    assert s["preview_status"] == "conflicts" and not s["can_merge"]
    assert [x["kind"] for x in s["preview_conflicts"]] == ["check failed"]
    assert "-1" not in str(s["preview_conflicts"])                    # the stored shape holds no value
