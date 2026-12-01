"""Browsing through the server's API (Phase 5c, decisions 63, 64): history, commits, diffs, compare,
and the promise that a reader without `view_data` never receives a row value or a key."""
from __future__ import annotations

import pytest

from pgv.core import remote as rm
from tests.integration.server_world import developer, make_server
from tests.integration.test_snapshot_restore import run

URL = "http://testserver/api/v1/repos/shop"
SECRET_NOTE = "salary=987654-planted"
SECRET_KEY = "eve.secret@example.com"
SCHEMA = f"""
CREATE TABLE person (email text PRIMARY KEY, note text);
INSERT INTO person SELECT 'p' || i || '@example.com', 'n' || i FROM generate_series(1, 200) i;
INSERT INTO person VALUES ('{SECRET_KEY}', 'before');
"""


@pytest.fixture
def world(create_database, tmp_path, monkeypatch):
    w = make_server(create_database, tmp_path, monkeypatch, repos=("shop", "other"), users=[
        ("alice", {"shop": ("write", True), "other": ("write", True)}),
        ("dana", {"shop": ("read", False)}),
        ("erin", {"shop": ("read", True)})])
    w.as_user("alice")
    repo, ws, source = developer(create_database, tmp_path, "dev", SCHEMA, URL)
    rm.push(repo, "origin", "main")
    first = repo.head("main")
    run(source, f"UPDATE person SET note = '{SECRET_NOTE}' WHERE email = '{SECRET_KEY}';"
                "INSERT INTO person VALUES ('new@example.com', 'hello'); DELETE FROM person WHERE email = 'p7@example.com'")
    second = ws.commit("main", "change the secret", "dev").commit
    rm.push(repo, "origin", "main")
    w.ids = (first, second)
    return w


def test_history_commit_and_diff(world):
    first, second = world.ids
    log = world.get("erin", "/api/v1/repos/shop/log").json()
    assert [c["id"] for c in log] == [second, first] and log[0]["message"] == "change the secret"
    c = world.get("erin", f"/api/v1/repos/shop/commits/{second}").json()
    assert c["parents"] == [first] and c["tables"]["public.person"]["rows"] == 201
    d = world.get("erin", "/api/v1/repos/shop/diff", params={"old": first, "new": "main"}).json()
    t = d["tables"]["public.person"]
    assert t["counts"] == {"added": 1, "removed": 1, "changed": 1, "key_changed": 0}
    assert t["changed"][0]["values"]["note"] == {"old": "before", "new": SECRET_NOTE}       # erin may see data
    assert t["changed"][0]["new_key"] == SECRET_KEY
    cmp = world.get("erin", "/api/v1/repos/shop/compare", params={"base": first, "head": "main"}).json()
    assert (cmp["merge_base"], cmp["ahead"], cmp["behind"]) == (first, 1, 0)
    assert world.get("erin", f"/api/v1/repos/shop/verify/{second}").json()["ok"]


def test_a_reader_without_view_data_never_receives_a_value_or_a_key(world):
    first, second = world.ids
    d = world.get("dana", "/api/v1/repos/shop/diff", params={"old": first, "new": second}).json()
    changed = d["tables"]["public.person"]["changed"][0]
    assert set(changed) == {"record", "columns"} and changed["columns"] == ["note"]      # identity + which columns
    bodies = [world.get("dana", p, params=q).text for p, q in [
        ("/api/v1/me", None), ("/api/v1/repos", None), ("/api/v1/repos/shop/info", None),
        ("/api/v1/repos/shop/refs", None), ("/api/v1/repos/shop/log", None),
        (f"/api/v1/repos/shop/commits/{second}", None),
        ("/api/v1/repos/shop/diff", {"old": first, "new": second}),
        ("/api/v1/repos/shop/compare", {"base": first, "head": second}),
        (f"/api/v1/repos/shop/verify/{second}", None)]]
    for chunk in [r.hash for r in __import__("pgv.core.restorer", fromlist=["x"]).load_commit(
            world.app.state.pgv.store, second).manifest.tables["public.person"].chunks]:
        bodies.append(world.get("dana", f"/api/v1/repos/shop/objects/chunk/{chunk}").text)   # refused
    for body in bodies:
        assert SECRET_NOTE not in body and SECRET_KEY not in body and "new@example.com" not in body


def test_commits_of_another_repository_are_not_found(world, create_database, tmp_path):
    world.as_user("alice")
    other, _, _ = developer(create_database, tmp_path, "dev2", "CREATE TABLE t (id int PRIMARY KEY)",
                            "http://testserver/api/v1/repos/other")
    rm.push(other, "origin", "main")
    foreign = other.head("main")
    assert world.get("erin", f"/api/v1/repos/shop/commits/{foreign}").status_code == 404     # shared store, still not
    assert world.get("erin", "/api/v1/repos/other/log").status_code == 404                  # no permission there


def test_every_page_carries_the_browser_security_headers(world):
    r = world.client.get("/some/page/of/the/app")
    csp = r.headers.get("content-security-policy", "")
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp and "script-src 'self'" in csp
    assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"
    api = world.get("erin", "/api/v1/me")
    assert api.headers["cache-control"] == "no-store"                    # API answers are never cached
