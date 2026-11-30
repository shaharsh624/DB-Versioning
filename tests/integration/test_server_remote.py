"""Push, fetch and clone through the team server (Phase 5b acceptance, decision 62).

The real server app runs in-process (FastAPI's test client); pgv's HTTP remote talks to it.  The
server has its own metadata database and encrypted store; the developers have theirs.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from pgv.core import remote as rm
from pgv.core.ancestry import Ancestry
from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.restorer import load_commit
from pgv.core.worktrees import Workspace, database_name_for
from pgv.errors import BranchMovedError, RepositoryError
from pgv.server.app import create_app
from pgv.server.config import ServerConfig
from pgv.storage import http as pgv_http
from pgv.storage.lazy import LazyObjectStore
from pgv.storage.local import LocalObjectStore
from pgv.storage.encrypted import new_master_key
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import full_state
from tests.integration.test_snapshot_restore import run

PW = "a long enough password"
URL = "http://testserver/api/v1/repos/shop"
SCHEMA = """
CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL, city text);
INSERT INTO staff (name) SELECT 's' || i FROM generate_series(1, 3000) i;
"""


def no_password(dsn: str) -> str:
    d = conninfo_to_dict(dsn)
    d.pop("password", None)
    return make_conninfo(**d)


@pytest.fixture
def world(create_database, databases, tmp_path, monkeypatch):
    monkeypatch.setenv("PGPASSWORD", conninfo_to_dict(ADMIN_DSN).get("password") or "")
    key = tmp_path / "server.key"
    key.write_text(new_master_key())
    monkeypatch.setenv("PGV_SERVER_ENCRYPTION_KEY_FILE", str(key))
    app = create_app(ServerConfig(no_password(create_database("pgv_hub_meta")), str(tmp_path / "hub")))
    client = TestClient(app)
    monkeypatch.setattr(pgv_http, "CLIENT_FACTORY", lambda url: client)
    acc = app.state.pgv.accounts
    acc.create_user("root", PW, is_admin=True)
    app.state.pgv.meta.create_repository("shop", str(tmp_path / "hub"), "public")
    tokens = {}
    for name, role, data in (("alice", "write", True), ("bob", "read", False), ("carol", "read", True)):
        u = acc.create_user(name, PW)
        acc.grant(name, "shop", role, data)
        tokens[name] = acc.create_token(u, "t")[1]
    tokens["root"] = acc.create_token(acc.user_named("root"), "t")[1]
    source = create_database("pgv_hub_a")
    run(source, SCHEMA)
    a = Repository.init(MetadataStore(create_database("pgv_hub_a_meta")), LocalObjectStore(tmp_path / "a"), "a",
                        source)[0]
    ws_a = Workspace(a, ADMIN_DSN)
    ws_a.commit("main", "base", "alice")
    rm.add_remote(a, "origin", URL, None)
    for n in ("hb", "hc"):
        databases.created.append(database_name_for(n, "main"))

    def as_user(name):
        monkeypatch.setenv("PGV_TOKEN", tokens[name])
    as_user("alice")
    return {"a": a, "ws_a": ws_a, "client": client, "as": as_user, "tmp": tmp_path, "tokens": tokens,
            "create_database": create_database, "app": app}


def clone(world, name, partial=False):
    local = LocalObjectStore(world["tmp"] / name)
    store = LazyObjectStore(local, None) if partial else local
    repo, t = rm.clone(MetadataStore(world["create_database"](f"pgv_{name}_meta")), store, name,
                       str(world["tmp"] / name), URL, "", "", partial=partial)
    ws = Workspace(repo, ADMIN_DSN)
    ws.checkout("main")
    return repo, ws, t


def test_push_and_clone_through_the_server_reproduce_every_commit(world):
    a, ws_a = world["a"], world["ws_a"]
    run(ws_a.dsn(ws_a.worktree("main")), "UPDATE staff SET city = 'Pune' WHERE id < 50")
    ws_a.commit("main", "second", "alice")
    t = rm.push(a, "origin", "main")
    assert t.commits == 2 and t.objects > 0
    assert rm.push(a, "origin", "main").notes == ["origin/main is up to date"]
    world["as"]("carol")
    b, ws_b, _ = clone(world, "hb")
    head = a.head("main")
    assert b.head("main") == head and Ancestry(b.store).ancestors(head) == Ancestry(a.store).ancestors(head)
    assert load_commit(b.store, head).manifest == load_commit(a.store, head).manifest
    assert full_state(ws_b.dsn(ws_b.worktree("main"))) == full_state(ws_a.dsn(ws_a.worktree("main")))
    c, ws_c, tc = clone(world, "hc", partial=True)                     # partial clone over HTTPS
    chunks = {r.hash for e in load_commit(c.store, head).manifest.tables.values() for r in e.chunks}
    assert tc.skipped_chunks and set(c.store.downloaded) == chunks


def test_permissions_are_enforced_by_the_server(world):
    a = world["a"]
    rm.push(a, "origin", "main")
    world["as"]("bob")                                                   # read, no view_data
    with pytest.raises(RepositoryError, match="view_data"):
        clone(world, "hb")
    run(world["ws_a"].dsn(world["ws_a"].worktree("main")), "UPDATE staff SET city = 'x' WHERE id = 1")
    world["ws_a"].commit("main", "more", "alice")
    with pytest.raises(RepositoryError, match="you can write"):            # a real change, from a reader
        rm.push(a, "origin", "main")
    world["as"]("alice")
    client, root = world["client"], {"Authorization": f"Bearer {world['tokens']['root']}"}
    assert client.put("/api/v1/repos/shop/protection/main", json={}, headers=root).status_code == 200
    with pytest.raises(RepositoryError, match="protected"):
        rm.push(a, "origin", "main")
    world["a"].meta.create_branch(a.id, "feature", a.head("main"))
    rm.push(a, "origin", "feature")                                      # unprotected: fine
    assert any(e["action"] == "push.branch" and e["outcome"] == "denied"
               for e in world["app"].state.pgv.accounts.audit_entries())


def test_an_interrupted_push_never_moves_the_server_branch(world):
    a = world["a"]

    def crash():
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        rm.push(a, "origin", "main", _before_move=crash)
    meta = world["app"].state.pgv.meta
    assert meta.branch_head(meta.get_repository("shop").id, "main") is None
    assert rm.push(a, "origin", "main").objects == 0
    assert meta.branch_head(meta.get_repository("shop").id, "main") == a.head("main")


def test_the_server_trusts_nothing_it_is_sent(world):
    a, client = world["a"], world["client"]
    alice = {"Authorization": f"Bearer {world['tokens']['alice']}"}
    h = "0" * 64
    r = client.put(f"/api/v1/repos/shop/objects/chunk/{h}", content=b"not what its name says", headers=alice)
    assert r.status_code == 400 and "does not match" in r.json()["error"]
    from pgv.storage.object_store import ObjectKind
    commit = a.head("main")
    loaded = load_commit(a.store, commit)
    for kind, obj in ((ObjectKind.COMMIT, commit), (ObjectKind.MANIFEST, loaded.commit.manifest),
                      (ObjectKind.SCHEMA, loaded.manifest.schema)):             # everything but the chunks
        client.put(f"/api/v1/repos/shop/objects/{kind.value}/{obj}", content=a.store.get(obj, kind), headers=alice)
    r = client.post("/api/v1/repos/shop/commits", json={"commits": [commit]}, headers=alice)
    assert r.status_code == 400 and "not uploaded" in r.json()["error"]
    meta = world["app"].state.pgv.meta
    assert meta.commit_ids(meta.get_repository("shop").id) == set()          # nothing recorded
    rm.push(a, "origin", "main")
    other = a.head("main")
    run(world["ws_a"].dsn(world["ws_a"].worktree("main")), "UPDATE staff SET city = 'y' WHERE id = 2")
    newer = world["ws_a"].commit("main", "newer", "alice").commit
    rm.push(a, "origin", "main")
    r = client.post("/api/v1/repos/shop/branches/main", json={"expected": newer, "new": other}, headers=alice)
    assert r.status_code == 409                                              # not a fast-forward
    with pytest.raises(BranchMovedError):                                    # the client reports it as a race
        pgv_http.HttpMetadata(URL).move_branch(None, "main", newer, other)


def test_the_client_checks_every_object_it_downloads(world, monkeypatch):
    rm.push(world["a"], "origin", "main")
    honest = world["client"]

    class FlipsAByte:                     # a dishonest network: the client must not trust the server
        def request(self, method, url, **kw):
            r = honest.request(method, url, **kw)
            if method == "GET" and "/objects/" in url and r.status_code == 200:
                body = bytearray(r.content)
                body[-1] ^= 1
                r._content = bytes(body)
            return r
    monkeypatch.setattr(pgv_http, "CLIENT_FACTORY", lambda url: FlipsAByte())
    world["as"]("carol")
    from pgv.errors import ObjectCorruptError
    with pytest.raises(ObjectCorruptError, match="does not match its name"):
        clone(world, "hb")


def test_plain_http_to_another_machine_is_refused(monkeypatch):
    monkeypatch.setattr(pgv_http, "CLIENT_FACTORY", None)
    with pytest.raises(RepositoryError, match="plain http"):
        pgv_http.split("http://db.example.com/api/v1/repos/shop")
    assert pgv_http.split("https://db.example.com/api/v1/repos/shop")[1] == "shop"
