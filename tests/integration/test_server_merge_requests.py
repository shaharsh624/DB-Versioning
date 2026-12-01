"""Merge requests on the team server (Phase 5d acceptance, decision 65), against real PostgreSQL:
the server's metadata database, its scratch databases, and a developer's own repository."""
from __future__ import annotations

import pytest

from pgv.core import remote as rm
from pgv.core.restorer import load_commit
from pgv.core.worktrees import Workspace
from pgv.merge.merger import merge_heads
from tests.conftest import ADMIN_DSN
from tests.integration.server_world import developer, make_server
from tests.integration.test_snapshot_restore import run

URL = "http://testserver/api/v1/repos/shop"
SCHEMA = """
CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL, city text);
INSERT INTO staff (name) SELECT 's' || i FROM generate_series(1, 200) i;
"""


@pytest.fixture
def world(create_database, tmp_path, monkeypatch):
    w = make_server(create_database, tmp_path, monkeypatch, scratch=True, users=[
        ("alice", {"shop": ("write", True)}), ("bob", {"shop": ("write", True)}), ("dana", {"shop": ("read", False)})])
    w.as_user("alice")
    repo, ws, source = developer(create_database, tmp_path, "dev", SCHEMA, URL)
    rm.push(repo, "origin", "main")
    w.dev = repo
    w.source = source

    def commit_to(branch: str, sql: str, message: str = "work") -> str:
        if repo.head(branch) is None:
            repo.meta.create_branch(repo.id, branch, repo.head("main"))
        run(source, sql)
        c = repo.commit(source, message, "dev", branch=branch).commit
        rm.push(repo, "origin", branch)
        return c
    w.commit_to = commit_to
    return w


def mr(world, user="alice", source="feature", target="main", title="feature work"):
    r = world.post(user, "/api/v1/repos/shop/merge-requests", json={"source": source, "target": target, "title": title})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def state(world, mr_id, user="alice"):
    return world.get(user, f"/api/v1/repos/shop/merge-requests/{mr_id}").json()


def server_head(world, branch):
    meta = world.app.state.pgv.meta
    return meta.branch_head(meta.get_repository("shop").id, branch)


def test_a_clean_request_merges_exactly_like_pgv_merge(world, tmp_path):
    world.commit_to("feature", "UPDATE staff SET city = 'Pune' WHERE id = 3", "feature")
    run(world.source, "UPDATE staff SET city = NULL WHERE id = 3")                     # main's view again
    world.commit_to("main", "UPDATE staff SET name = 'Main' WHERE id = 5", "main moves")
    target_before, source_head = server_head(world, "main"), server_head(world, "feature")
    m = mr(world)
    s = state(world, m)
    assert s["preview_status"] == "clean" and s["fresh"] and s["can_merge"], s
    assert world.post("alice", f"/api/v1/repos/shop/merge-requests/{m}/merge").status_code == 202
    s = state(world, m)
    assert s["state"] == "merged" and server_head(world, "main") == s["merged_commit"]
    # the same merge, done locally by the engine `pgv merge` uses: the same database content
    store = world.app.state.pgv.store
    local = merge_heads(world.dev, Workspace(world.dev, ADMIN_DSN), "main", target_before, source_head,
                        source_label="feature", author="dev", dry_run=False)
    assert load_commit(world.dev.store, local.commit).manifest == load_commit(store, s["merged_commit"]).manifest


def test_conflicts_block_the_merge_and_their_details_need_view_data(world):
    world.commit_to("feature", "UPDATE staff SET city = 'Pune' WHERE id = 3")
    run(world.source, "UPDATE staff SET city = NULL WHERE id = 3")
    world.commit_to("main", "UPDATE staff SET city = 'Oslo' WHERE id = 3")
    m = mr(world)
    s = state(world, m)
    assert s["preview_status"] == "conflicts" and not s["can_merge"]
    assert s["preview_conflicts"] == [{"kind": "modify/modify", "table": "public.staff",
                                       "record": s["preview_conflicts"][0]["record"], "columns": ["city"],
                                       "choices": ["ours", "theirs", "edit"]}]
    assert world.post("alice", f"/api/v1/repos/shop/merge-requests/{m}/merge").status_code == 409
    detailed = world.get("alice", f"/api/v1/repos/shop/merge-requests/{m}/conflicts").json()
    assert "detail" in detailed["conflicts"][0]
    hidden = world.get("dana", f"/api/v1/repos/shop/merge-requests/{m}/conflicts")
    assert "detail" not in hidden.json()["conflicts"][0] and "Oslo" not in hidden.text and "Pune" not in hidden.text


def test_a_preview_goes_stale_when_a_branch_moves(world):
    world.commit_to("feature", "UPDATE staff SET city = 'A' WHERE id = 1")
    m = mr(world)
    assert state(world, m)["can_merge"]
    world.commit_to("feature", "UPDATE staff SET city = 'B' WHERE id = 2")
    s = state(world, m)
    assert not s["fresh"] and not s["can_merge"] and any("out of date" in b for b in s["blockers"])
    world.post("alice", f"/api/v1/repos/shop/merge-requests/{m}/preview")
    assert state(world, m)["can_merge"]


def test_required_approvals_count_only_others_on_the_current_head(world):
    root = world.headers("root")
    world.client.put("/api/v1/repos/shop/protection/main", json={"required_approvals": 1}, headers=root)
    world.commit_to("feature", "UPDATE staff SET city = 'A' WHERE id = 1")
    m = mr(world)
    assert not state(world, m)["can_merge"]
    assert world.post("alice", f"/api/v1/repos/shop/merge-requests/{m}/approve").status_code == 403   # the author
    assert world.post("dana", f"/api/v1/repos/shop/merge-requests/{m}/approve").status_code == 404    # a reader
    world.post("bob", f"/api/v1/repos/shop/merge-requests/{m}/approve")
    assert state(world, m)["can_merge"]
    world.commit_to("feature", "UPDATE staff SET city = 'B' WHERE id = 2")                         # new head
    world.post("alice", f"/api/v1/repos/shop/merge-requests/{m}/preview")
    s = state(world, m)
    assert not s["can_merge"] and any("approval" in b for b in s["blockers"])
    world.post("dana", f"/api/v1/repos/shop/merge-requests/{m}/comments", json={"body": "looks good to me"})
    assert state(world, m)["comments"][0]["body"] == "looks good to me"                           # readers comment


def test_two_requests_racing_for_the_same_branch(world):
    world.commit_to("feature", "UPDATE staff SET city = 'A' WHERE id = 1")
    run(world.source, "UPDATE staff SET city = NULL WHERE id = 1")
    world.commit_to("other", "UPDATE staff SET city = 'B' WHERE id = 2")
    first, second = mr(world), mr(world, source="other", title="other work")
    assert state(world, first)["can_merge"] and state(world, second)["can_merge"]
    world.post("alice", f"/api/v1/repos/shop/merge-requests/{first}/merge")
    assert state(world, first)["state"] == "merged"
    r = world.post("alice", f"/api/v1/repos/shop/merge-requests/{second}/merge")          # main moved: told so
    assert r.status_code == 409 and "out of date" in r.json()["error"]
    world.post("alice", f"/api/v1/repos/shop/merge-requests/{second}/preview")
    assert world.post("alice", f"/api/v1/repos/shop/merge-requests/{second}/merge").status_code == 202
    assert state(world, second)["state"] == "merged"
