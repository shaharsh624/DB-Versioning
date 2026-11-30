"""Encrypted remotes (Phase 4f, decision 54), against real PostgreSQL and a real folder store."""
from __future__ import annotations

import os

import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from pgv.core import remote as rm
from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.worktrees import Workspace, database_name_for
from pgv.errors import ObjectCorruptError, RepositoryError
from pgv.storage.encrypted import new_master_key
from pgv.storage.lazy import LazyObjectStore
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import full_state
from tests.integration.test_snapshot_restore import run

SECRET = "salary-of-eve-424242"
SCHEMA = f"""
CREATE TABLE person (id serial PRIMARY KEY, name text NOT NULL, note text);
INSERT INTO person (name, note) SELECT 'p' || i, CASE WHEN i = 77 THEN '{SECRET}' END FROM generate_series(1, 2000) i;
"""


def no_password(dsn: str) -> str:
    d = conninfo_to_dict(dsn)
    d.pop("password", None)
    return make_conninfo(**d)


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("PGPASSWORD", conninfo_to_dict(ADMIN_DSN).get("password") or "")
    key = tmp_path / "keys" / "remote.key"
    key.parent.mkdir()
    key.write_text(new_master_key() + "\n")
    monkeypatch.setenv("PGV_ENCRYPTION_KEY_FILE", str(key))
    monkeypatch.delenv("PGV_ENCRYPTION_KEY", raising=False)
    return key


@pytest.fixture
def world(create_database, databases, tmp_path):
    source = create_database("pgv_ea")
    run(source, SCHEMA)
    a = Repository.init(MetadataStore(create_database("pgv_ea_meta")), LocalObjectStore(tmp_path / "a"), "ea",
                        source)[0]
    ws_a = Workspace(a, ADMIN_DSN)
    ws_a.commit("main", "base", "alice")
    meta = no_password(create_database("pgv_eremote_meta"))
    rm.add_remote(a, "origin", str(tmp_path / "remote"), meta, "shared", encrypted=True)
    for n in ("eb", "ec", "ed"):
        databases.created.append(database_name_for(n, "main"))
    return {"a": a, "ws_a": ws_a, "remote": tmp_path / "remote", "meta": meta, "tmp": tmp_path,
            "create_database": create_database}


def clone(world, name, *, partial=False, encrypted=True):
    local = LocalObjectStore(world["tmp"] / name)
    store = LazyObjectStore(local, rm.open_store(str(world["remote"]))) if partial else local
    repo, _ = rm.clone(MetadataStore(world["create_database"](f"pgv_{name}_meta")), store, name,
                       str(world["tmp"] / name), str(world["remote"]), world["meta"], "shared",
                       partial=partial, encrypted=encrypted)
    ws = Workspace(repo, ADMIN_DSN)
    ws.checkout("main")
    return repo, ws


def remote_files(world):
    return [p for p in (world["remote"] / "objects").rglob("*") if p.is_file()]


def test_an_encrypted_remote_round_trips_and_reveals_nothing(world):
    a, ws_a = world["a"], world["ws_a"]
    t = rm.push(a, "origin", "main")
    assert t.objects > 0
    files = remote_files(world)
    assert files and not any(SECRET.encode() in p.read_bytes() for p in files)          # no row text
    normal_names = {h for h, _, _ in a.store.iter_objects()}
    assert not {p.parent.name + p.name for p in files} & normal_names                  # no guessable names
    assert rm.push(a, "origin", "main").notes == ["origin/main is up to date"]
    b, ws_b = clone(world, "eb")
    assert full_state(ws_b.dsn(ws_b.worktree("main"))) == full_state(ws_a.dsn(ws_a.worktree("main")))
    c, ws_c = clone(world, "ec", partial=True)                                          # lazy + decrypting
    assert c.store.downloaded and full_state(ws_c.dsn(ws_c.worktree("main"))) == full_state(
        ws_a.dsn(ws_a.worktree("main")))
    assert c.verify("main").ok


def test_a_retried_push_writes_nothing_new(world):
    a = world["a"]

    def crash():
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        rm.push(a, "origin", "main", _before_move=crash)
    before = {p: p.read_bytes() for p in remote_files(world)}
    assert rm.push(a, "origin", "main").objects == 0                    # the same object -> the same bytes
    assert {p: p.read_bytes() for p in remote_files(world)} == before


def test_wrong_missing_or_unexpected_keys_are_refused(world, env, monkeypatch, tmp_path):
    rm.push(world["a"], "origin", "main")
    with pytest.raises(RepositoryError, match="is encrypted"):
        clone(world, "eb", encrypted=False)                               # does not know: refused, not garbage
    other = tmp_path / "keys" / "other.key"
    other.write_text(new_master_key())
    monkeypatch.setenv("PGV_ENCRYPTION_KEY_FILE", str(other))
    with pytest.raises(RepositoryError, match="does not match"):
        clone(world, "ec")
    monkeypatch.delenv("PGV_ENCRYPTION_KEY_FILE")
    with pytest.raises(RepositoryError, match="PGV_ENCRYPTION_KEY_FILE"):
        clone(world, "ed")


def test_a_changed_byte_or_swapped_objects_are_detected(world):
    rm.push(world["a"], "origin", "main")
    files = sorted(remote_files(world), key=lambda p: p.stat().st_size)
    small, big = files[0], files[-1]
    small_bytes, big_bytes = small.read_bytes(), big.read_bytes()
    small.write_bytes(big_bytes)                                           # swap two objects' contents
    big.write_bytes(small_bytes)
    with pytest.raises(ObjectCorruptError, match="cannot be decrypted"):
        clone(world, "eb")
    small.write_bytes(small_bytes)
    big.write_bytes(big_bytes[:-1] + bytes([big_bytes[-1] ^ 1]))           # flip one bit
    with pytest.raises(ObjectCorruptError, match="cannot be decrypted"):
        clone(world, "ec")


def test_a_remote_with_unencrypted_commits_cannot_become_encrypted(world, create_database, tmp_path):
    a = world["a"]
    plain = no_password(create_database("pgv_plain_meta"))
    rm.add_remote(a, "plain", str(tmp_path / "plain"), plain, "shared")
    rm.push(a, "plain", "main")
    rm.add_remote(a, "now_secret", str(tmp_path / "plain"), plain, "shared", encrypted=True)
    with pytest.raises(RepositoryError, match="unencrypted commits"):
        rm.push(a, "now_secret", "main")
    assert os.listdir(tmp_path / "plain" / "objects")                      # untouched
