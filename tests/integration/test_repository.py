"""Metadata database and the commit protocol against real PostgreSQL."""
from __future__ import annotations

import logging
import threading

import psycopg
import pytest

from pgv.core.metadata import MIGRATIONS, MetadataStore
from pgv.core.repository import Repository, safe_error
from pgv.errors import (
    BranchMovedError, ChunkTooLargeError, NothingToCommitError, ObjectNotFoundError, RepositoryError,
    RestoreTargetNotEmptyError,
    UnsupportedSchemaError,
)
from pgv.postgres.connection import connect, mask_dsn
from pgv.storage.local import LocalObjectStore
from pgv.storage.object_store import ObjectKind

MARKER = "ROWDATA-7f3a"          # a value that must never show up in logs or the journal


@pytest.fixture
def meta(create_database) -> MetadataStore:
    return MetadataStore(create_database("pgv_meta"))


@pytest.fixture
def store(tmp_path) -> LocalObjectStore:
    return LocalObjectStore(tmp_path / "objects")


@pytest.fixture
def source(create_database) -> str:
    dsn = create_database()
    with connect(dsn) as c:
        c.execute(f"""CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL UNIQUE);
                      INSERT INTO staff (name) SELECT '{MARKER}-' || i FROM generate_series(1, 2000) i;""")
        c.commit()
    return dsn


@pytest.fixture
def repo(meta, store, source) -> Repository:
    return Repository.init(meta, store, "demo", source)[0]


def run(dsn: str, statement: str) -> None:
    with connect(dsn) as c:
        c.execute(statement)
        c.commit()


# -- metadata database ------------------------------------------------------------

def test_migrate_is_idempotent_and_safe_to_run_concurrently(meta):
    assert meta.schema_version() == 0
    errors: list[BaseException] = []

    def go():
        try:
            meta.migrate()
        except BaseException as exc:      # pragma: no cover - reported below
            errors.append(exc)
    threads = [threading.Thread(target=go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert meta.migrate() == meta.schema_version() == len(MIGRATIONS)


def test_commit_history_is_append_only(repo, source, meta):
    repo.commit(source, "first", "me")
    run(source, "UPDATE staff SET name = 'x' WHERE id = 1")
    repo.commit(source, "second", "me")              # so commit_parents has a row (row triggers need rows)
    with psycopg.connect(meta._dsn) as c:
        for statement in ("UPDATE pgv_meta.commits SET message = 'rewritten'",
                          "DELETE FROM pgv_meta.commits",
                          "TRUNCATE pgv_meta.commits CASCADE",
                          "DELETE FROM pgv_meta.commit_parents"):
            with pytest.raises(psycopg.errors.RestrictViolation, match="append-only"):
                with c.transaction():
                    c.execute(statement)


def test_metadata_newer_than_pgv_is_refused(meta):
    meta.migrate()
    with psycopg.connect(meta._dsn) as c:
        c.execute("INSERT INTO pgv_meta.schema_version (version) VALUES (99)")
        c.commit()
    with pytest.raises(RepositoryError, match="newer than this pgv"):
        meta.migrate()


# -- init -------------------------------------------------------------------------

def test_init_refuses_unsupported_database_and_leaves_nothing_behind(meta, store, create_database):
    bad = create_database()
    run(bad, "CREATE TABLE no_key (a int); CREATE TYPE pair AS (a int, b point)")
    with pytest.raises(UnsupportedSchemaError) as exc:
        Repository.init(meta, store, "bad", bad)
    assert len(exc.value.problems) == 2
    assert meta.repository_names() == []
    assert list(store.objects.rglob("*")) == []


def test_init_twice_with_the_same_name_is_refused(repo, meta, store, source):
    with pytest.raises(RepositoryError, match="already exists"):
        Repository.init(meta, store, "demo", source)
    assert Repository.open(meta, store, "demo").id == repo.id


# -- commit -----------------------------------------------------------------------

def test_commit_moves_the_branch_and_is_recorded(repo, source, meta):
    r1 = repo.commit(source, "first", "me")
    assert repo.head() == r1.commit and r1.parent is None and r1.objects_written > 3
    run(source, "INSERT INTO staff (name) VALUES ('new')")
    r2 = repo.commit(source, "second", "me")
    assert r2.parent == r1.commit and repo.head() == r2.commit
    assert [h for h, _ in repo.log()] == [r2.commit, r1.commit]
    assert meta.commit_ids(repo.id) == {r1.commit, r2.commit}
    ops = meta.operations(repo.id)
    assert [(o.kind, o.status) for o in ops] == [("commit", "done"), ("commit", "done")]
    assert repo.resolve("main") == r2.commit and repo.resolve(r1.commit) == r1.commit
    with pytest.raises(RepositoryError):
        repo.resolve("nope")


def record_fake_commit(meta, repo_id, commit_id):
    """A row in the commit records only (no object): enough to make an id prefix ambiguous."""
    with psycopg.connect(meta._dsn) as c:
        c.execute("INSERT INTO pgv_meta.commits (repository_id, commit_id, manifest_id, message, author,"
                  " committed_at, pg_major) VALUES (%s, %s, %s, 'fake', 'test', now(), 16)",
                  (repo_id, commit_id, "0" * 64))


def other_id(commit, keep):
    """`commit` with everything after the first `keep` characters changed."""
    return commit[:keep] + "".join("0" if ch != "0" else "1" for ch in commit[keep:])


def test_a_commit_can_be_named_by_the_start_of_its_id(repo, source, meta, store, create_database):
    r1 = repo.commit(source, "first", "me")
    run(source, "INSERT INTO staff (name) VALUES ('new')")
    r2 = repo.commit(source, "second", "me")
    assert repo.resolve(r1.commit[:12]) == r1.commit                # what pgv prints
    assert repo.resolve(r1.commit[:7].upper()) == r1.commit         # 7 is enough; case does not matter
    assert repo.verify(r2.commit[:12]).ok
    for short in (r1.commit[:6], "zz" + r1.commit[2:12]):           # too short, not an id
        with pytest.raises(RepositoryError, match="first 7 or more characters"):
            repo.resolve(short)
    # another repository in the same records with a commit starting the same way does not count
    other = Repository.init(meta, store, "other", create_database())[0]
    record_fake_commit(meta, other.id, other_id(r1.commit, 12))
    assert repo.resolve(r1.commit[:12]) == r1.commit
    # a second commit of THIS repository starting the same way makes the short form ambiguous
    record_fake_commit(meta, repo.id, other_id(r1.commit, 9))
    with pytest.raises(RepositoryError, match="ambiguous: 2 commits") as exc:
        repo.resolve(r1.commit[:8])
    assert r1.commit[:16] in str(exc.value)
    assert repo.resolve(r1.commit[:10]) == r1.commit                # more characters settle it
    # a branch with the same spelling as an id prefix wins, as in Git
    meta.create_branch(repo.id, r1.commit[:7], r2.commit)
    assert repo.resolve(r1.commit[:7]) == r2.commit


def test_nothing_to_commit(repo, source, meta):
    r1 = repo.commit(source, "first", "me")
    with pytest.raises(NothingToCommitError):
        repo.commit(source, "again", "me")
    assert repo.head() == r1.commit
    assert meta.operations(repo.id)[-1].detail == "nothing to commit"
    r2 = repo.commit(source, "empty on purpose", "me", allow_empty=True)
    assert r2.parent == r1.commit and r2.commit != r1.commit


def test_failure_right_before_publish_moves_nothing(repo, source, meta, store):
    r1 = repo.commit(source, "first", "me")
    run(source, "UPDATE staff SET name = 'changed' WHERE id = 1")

    def crash():
        raise RuntimeError("simulated crash before publish")
    with pytest.raises(RuntimeError):
        repo.commit(source, "second", "me", _before_publish=crash)
    assert repo.head() == r1.commit
    assert meta.commit_ids(repo.id) == {r1.commit}
    assert meta.operations(repo.id)[-1].status == "failed"
    assert meta.operations(repo.id)[-1].error == "RuntimeError"
    r2 = repo.commit(source, "second", "me")           # retry simply works
    assert r2.parent == r1.commit and store.temp_files() == []


class FailingStore:
    """Wraps a store; the Nth chunk write fails like a full disk."""

    def __init__(self, inner: LocalObjectStore, fail_on_chunk: int):
        self.inner, self.fail_on, self.chunk_puts = inner, fail_on_chunk, 0

    def put(self, kind, payload):
        if kind == ObjectKind.CHUNK:
            self.chunk_puts += 1
            if self.chunk_puts == self.fail_on:
                import pgv.storage.local as local_mod
                real = local_mod.os.fsync
                local_mod.os.fsync = lambda fd: (_ for _ in ()).throw(OSError(28, "No space left on device"))
                try:
                    return self.inner.put(kind, payload)
                finally:
                    local_mod.os.fsync = real
        return self.inner.put(kind, payload)

    def get(self, h, kind):
        return self.inner.get(h, kind)

    def exists(self, h):
        return self.inner.exists(h)


def test_disk_failure_on_second_chunk_write(meta, store, source):
    failing = FailingStore(store, fail_on_chunk=2)
    repo = Repository.init(meta, failing, "demo", source)[0]
    with pytest.raises(OSError, match="No space left"):
        repo.commit(source, "first", "me")
    assert repo.head() is None and meta.commit_ids(repo.id) == set()
    assert store.temp_files() == []
    assert meta.operations(repo.id)[-1].error == "OSError"
    r = repo.commit(source, "first", "me")              # disk "freed": retry succeeds
    assert repo.head() == r.commit
    assert repo.verify("main").ok


@pytest.mark.parametrize("with_parent", [False, True])
def test_two_writers_racing_for_the_same_branch(meta, store, source, with_parent):
    a = Repository.init(meta, store, "demo", source)[0]
    b = Repository.open(meta, store, "demo")
    base = a.commit(source, "base", "a").commit if with_parent else None
    run(source, "UPDATE staff SET name = 'by a' WHERE id = 2")
    winner: list[str] = []

    def b_commits_first():
        run(source, "UPDATE staff SET name = 'by b' WHERE id = 3")
        winner.append(b.commit(source, "b wins", "b").commit)
    with pytest.raises(BranchMovedError):
        a.commit(source, "a loses", "a", _before_publish=b_commits_first)
    assert a.head() == winner[0]
    assert meta.commit_ids(a.id) == ({base} if base else set()) | {winner[0]}
    # B captured the same database, so it already holds A's edit; A retries with a new one
    run(source, "UPDATE staff SET name = 'a again' WHERE id = 4")
    retry = a.commit(source, "a again", "a")
    assert retry.parent == winner[0] and a.head() == retry.commit


def test_journal_and_logs_hold_no_row_data_or_passwords(repo, source, meta, create_database, caplog):
    caplog.set_level(logging.DEBUG, logger="pgv")
    repo.commit(source, "first", "me")
    run(source, f"INSERT INTO staff (name) VALUES ('{MARKER}-x' || repeat('z', 5000))")
    with pytest.raises(ChunkTooLargeError):
        repo.commit(source, "too big", "me", max_chunk_bytes=2000)
    repo.restore("main", create_database())
    target = create_database()
    run(target, "CREATE TABLE staff (id int); INSERT INTO staff VALUES (1)")
    with pytest.raises(RestoreTargetNotEmptyError):
        repo.restore("main", target)
    journal = " ".join(f"{o.detail} {o.error}" for o in meta.operations(repo.id))
    everything = journal + " " + caplog.text
    assert MARKER not in everything
    assert ":pgv@" not in everything and "password" not in everything.lower()
    assert [o.status for o in meta.operations(repo.id)] == ["done", "failed", "done", "failed"]



def test_safe_error_never_includes_the_message():
    exc = psycopg.errors.UniqueViolation(f"Key (name)=({MARKER}) already exists")
    assert MARKER not in safe_error(exc) and safe_error(exc).startswith("UniqueViolation")
    assert safe_error(ValueError(MARKER)) == "ValueError"


@pytest.mark.parametrize("dsn", [
    "postgresql://pgv:s3cret@localhost:5432/db",
    "host=localhost user=pgv password=s3cret dbname=db",
    "postgresql://pgv:s3cret@localhost/db?sslmode=require",
])
def test_mask_dsn(dsn):
    masked = mask_dsn(dsn)
    assert "s3cret" not in masked and "***" in masked and "localhost" in masked


def test_mask_dsn_of_garbage_reveals_nothing():
    assert "s3cret" not in mask_dsn("not a dsn ' password=s3cret")


class LyingStore(FailingStore):
    """Reports the Nth chunk as written, but it never reaches the disk."""

    def put(self, kind, payload):
        if kind == ObjectKind.CHUNK:
            self.chunk_puts += 1
            if self.chunk_puts == self.fail_on:
                result = self.inner.put(kind, payload)
                self.inner.path_for(result.hash).unlink()
                return result
        return self.inner.put(kind, payload)


def test_commit_is_not_published_if_an_object_is_missing(meta, store, source):
    repo = Repository.init(meta, LyingStore(store, fail_on_chunk=3), "demo", source)[0]
    with pytest.raises(ObjectNotFoundError, match="nothing was published"):
        repo.commit(source, "first", "me")
    assert repo.head() is None and meta.commit_ids(repo.id) == set()
