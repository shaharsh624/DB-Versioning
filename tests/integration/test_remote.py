"""Remote repositories through a folder remote (Phase 4e acceptance, decision 51).

Two independent pgv repositories (own metadata database, own object store, own working
databases) exchange commits through a third one, the remote.
"""
from __future__ import annotations

import os
import uuid
import zlib

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from pgv.core import remote as rm
from pgv.core.ancestry import Ancestry
from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.restorer import load_commit
from pgv.core.worktrees import Workspace, database_name_for
from pgv.errors import ObjectCorruptError, RepositoryError
from pgv.merge.merger import merge_into
from pgv.postgres.connection import connect
from pgv.storage.lazy import LazyObjectStore
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import full_state
from tests.integration.test_snapshot_restore import run

SCHEMA = """
CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL, city text);
CREATE TABLE note (id serial PRIMARY KEY, staff_id int REFERENCES staff, body text);
INSERT INTO staff (name) SELECT 's' || i FROM generate_series(1, 3000) i;
INSERT INTO note (staff_id, body) SELECT 1 + i % 3000, repeat('n', 50) FROM generate_series(1, 3000) i;
"""


def no_password(dsn: str) -> str:
    d = conninfo_to_dict(dsn)
    d.pop("password", None)
    return make_conninfo(**d)


@pytest.fixture(autouse=True)
def password_from_environment(monkeypatch):
    # what a user does: the password lives in the environment (or pgpass), never in pgv's records
    monkeypatch.setenv("PGPASSWORD", conninfo_to_dict(ADMIN_DSN).get("password") or os.environ.get("PGPASSWORD", ""))


S3_BASE = os.environ.get("PGV_TEST_S3")      # e.g. s3://pgv-test (a bucket on MinIO); endpoint via AWS_ENDPOINT_URL


@pytest.fixture(params=["folder", "s3"])
def remote_uri(request, tmp_path):
    """The SAME tests run against a folder remote and an S3-compatible one (decision 51)."""
    if request.param == "folder":
        return str(tmp_path / "remote")
    if not S3_BASE:
        pytest.skip("no S3 test server configured (set PGV_TEST_S3=s3://bucket and AWS_ENDPOINT_URL, "
                    "AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY)")
    return f"{S3_BASE.rstrip('/')}/run-{uuid.uuid4().hex}"           # a fresh prefix per test


@pytest.fixture
def world(create_database, databases, tmp_path, remote_uri):
    """Repository A (with its source database as main's working database) and an empty remote."""
    source = create_database("pgv_ra")
    run(source, SCHEMA)
    a = Repository.init(MetadataStore(create_database("pgv_ra_meta")), LocalObjectStore(tmp_path / "a"), "ra",
                        source)[0]
    ws_a = Workspace(a, ADMIN_DSN)
    ws_a.commit("main", "base", "alice")
    remote_meta = no_password(create_database("pgv_remote_meta"))
    rm.add_remote(a, "origin", remote_uri, remote_meta, "shared")
    for n in ("rb", "rc"):
        databases.created.append(database_name_for(n, "main"))
    yield {"a": a, "ws_a": ws_a, "remote_store": remote_uri, "remote_meta": remote_meta,
           "tmp": tmp_path, "create_database": create_database}
    with psycopg.connect(ADMIN_DSN) as c:
        left = [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname ~ '^r[abc]_merge_'")]
    for name in left:
        ws_a._drop(name)


def clone(world, name: str, partial: bool = False):
    local = LocalObjectStore(world["tmp"] / name)
    store = LazyObjectStore(local, rm.open_store(world["remote_store"])) if partial else local
    meta = MetadataStore(world["create_database"](f"pgv_{name}_meta"))
    repo, t = rm.clone(meta, store, name, str(world["tmp"] / name), world["remote_store"], world["remote_meta"],
                       "shared", partial=partial)
    ws = Workspace(repo, ADMIN_DSN)
    ws.checkout("main")
    return repo, ws, t


def history(repo: Repository, head: str) -> set[str]:
    return Ancestry(repo.store).ancestors(head)


def test_push_and_clone_reproduce_every_commit_exactly(world):
    a, ws_a = world["a"], world["ws_a"]
    run(ws_a.dsn(ws_a.worktree("main")), "UPDATE staff SET city = 'Pune' WHERE id < 10")
    ws_a.commit("main", "second", "alice")
    t = rm.push(a, "origin", "main")
    assert t.commits == 2 and t.objects > 0
    b, ws_b, _ = clone(world, "rb")
    head = a.head("main")
    assert b.head("main") == head and b.meta.remote_refs(b.id) == {"origin/main": head}
    assert history(b, head) == history(a, head)                       # same commits, same ids
    for c in history(a, head):                                        # ... and the same bytes behind them
        assert load_commit(b.store, c).manifest == load_commit(a.store, c).manifest
    assert full_state(ws_b.dsn(ws_b.worktree("main"))) == full_state(ws_a.dsn(ws_a.worktree("main")))
    assert b.verify(head).ok
    assert rm.push(a, "origin", "main").notes == ["origin/main is up to date"]


def test_a_second_push_sends_only_what_the_remote_lacks(world):
    a, ws_a = world["a"], world["ws_a"]
    first = rm.push(a, "origin", "main")
    run(ws_a.dsn(ws_a.worktree("main")), "UPDATE staff SET city = 'Oslo' WHERE id = 1")
    ws_a.commit("main", "one row", "alice")
    second = rm.push(a, "origin", "main")
    assert second.commits == 1 and 0 < second.objects < first.objects        # unchanged chunks stay where they are


def test_an_interrupted_push_never_moves_the_remote_branch(world):
    a = world["a"]
    remote_side = rm.remote(a, "origin")

    def crash():
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        rm.push(a, "origin", "main", _before_move=crash)
    info = remote_side.meta.get_repository("shared")
    assert remote_side.meta.branch_head(info.id, "main") is None      # objects arrived, the branch did not move
    retry = rm.push(a, "origin", "main")
    assert retry.objects == 0                                          # everything had arrived: just continue
    assert remote_side.meta.branch_head(info.id, "main") == a.head("main")


def test_diverged_work_is_refused_then_fetched_merged_and_pushed(world):
    a, ws_a = world["a"], world["ws_a"]
    rm.push(a, "origin", "main")
    b, ws_b, _ = clone(world, "rb")
    run(ws_b.dsn(ws_b.worktree("main")), "UPDATE staff SET city = 'Bergen' WHERE id = 2")
    ws_b.commit("main", "bob", "bob")
    rm.push(b, "origin", "main")
    run(ws_a.dsn(ws_a.worktree("main")), "UPDATE staff SET name = 'Alice' WHERE id = 2")
    ws_a.commit("main", "alice", "alice")
    with pytest.raises(RepositoryError, match="fetch and merge"):
        rm.push(a, "origin", "main")
    f = rm.fetch(a, "origin")
    assert f.commits == 1 and a.resolve("origin/main") == b.head("main")
    r = merge_into(ws_a, "main", "origin/main", author="alice")
    assert r.kind == "merge" and r.worktree_updated
    rm.push(a, "origin", "main")
    rm.fetch(b, "origin")
    assert merge_into(ws_b, "main", "origin/main", author="bob").kind == "fast-forward"
    with connect(ws_b.dsn(ws_b.worktree("main"))) as c:
        assert c.execute("SELECT name, city FROM staff WHERE id = 2").fetchone() == ("Alice", "Bergen")


def test_a_partial_clone_downloads_only_the_chunks_it_needs(world):
    a, ws_a = world["a"], world["ws_a"]
    old = a.head("main")
    run(ws_a.dsn(ws_a.worktree("main")), "DELETE FROM note; INSERT INTO note (staff_id, body) "
                                         "SELECT 1 + i % 3000, repeat('m', 60) FROM generate_series(1, 3000) i")
    ws_a.commit("main", "new notes", "alice")
    rm.push(a, "origin", "main")
    c, ws_c, t = clone(world, "rc", partial=True)
    head = c.head("main")

    def chunks(commit):
        return {ref.hash for e in load_commit(c.store, commit).manifest.tables.values() for ref in e.chunks}
    assert t.objects > 0 and t.skipped_chunks == len(chunks(head) | chunks(old))   # no chunk at clone time
    assert set(c.store.downloaded) == chunks(head)                    # checkout fetched exactly the head's
    c.store.downloaded.clear()
    target = world["create_database"]("pgv_rc_old")
    c.restore(old, target)
    assert set(c.store.downloaded) == chunks(old) - chunks(head)      # then only what the old commit adds
    assert full_state(ws_c.dsn(ws_c.worktree("main"))) == full_state(ws_a.dsn(ws_a.worktree("main")))


def test_a_damaged_object_on_the_remote_is_never_fetched(world):
    a = world["a"]
    rm.push(a, "origin", "main")
    store = rm.open_store(world["remote_store"])
    manifest = load_commit(store, a.head("main")).commit.manifest
    damaged = zlib.compress(b"manifest\n" + b"not what was stored", 1)
    if hasattr(store, "path_for"):
        store.path_for(manifest).write_bytes(damaged)                 # damage it in place
    else:
        store._overwrite_raw(manifest, damaged)
    with pytest.raises(ObjectCorruptError):
        clone(world, "rb")


def test_a_password_is_never_stored(world):
    with pytest.raises(RepositoryError, match="password"):
        rm.add_remote(world["a"], "other", "x", ADMIN_DSN, "shared")


def test_garbage_collection_keeps_what_was_fetched(world):
    from datetime import timedelta

    from pgv.core.gc import collect_garbage
    a, ws_a = world["a"], world["ws_a"]
    rm.push(a, "origin", "main")
    b, ws_b, _ = clone(world, "rb")
    run(ws_b.dsn(ws_b.worktree("main")), "UPDATE staff SET city = 'Bergen' WHERE id = 3")
    ws_b.commit("main", "bob", "bob")
    rm.push(b, "origin", "main")
    rm.fetch(a, "origin")                          # only origin/main points at the new commit here
    collect_garbage(a, apply=True, grace=timedelta(0))
    assert a.verify("origin/main").ok
