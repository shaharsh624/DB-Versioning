"""Long captures: progress, timeout, cancellation, Ctrl-C, slow warning (Phase 4a, decision 40)."""
from __future__ import annotations

import threading
import time

import psycopg
import pytest

from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.snapshotter import snapshot
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from psycopg.conninfo import conninfo_to_dict


@pytest.fixture
def repo_and_source(create_database, tmp_path):
    source = create_database("pgv_cap")
    with connect(source) as c:
        c.execute("CREATE TABLE a (id serial PRIMARY KEY, pad text); CREATE TABLE b (id serial PRIMARY KEY, pad text);"
                  "INSERT INTO a (pad) SELECT repeat('x', 200) FROM generate_series(1, 20000);"
                  "INSERT INTO b (pad) SELECT 'y' FROM generate_series(1, 10)")
        c.commit()
    repo = Repository.init(MetadataStore(create_database("pgv_cap_meta")), LocalObjectStore(tmp_path / "o"),
                           "cap", source)[0]
    return repo, source


def assert_nothing_happened(repo, source, error_class: str):
    assert repo.head("main") is None and repo.meta.commit_ids(repo.id) == set()
    last = repo.meta.operations(repo.id)[-1]
    assert last.status == "failed" and last.error.startswith(error_class)
    db = conninfo_to_dict(source)["dbname"]
    with psycopg.connect(ADMIN_DSN) as c:            # no transaction left open on the user's database
        left = c.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = %s AND state LIKE 'idle in%%'",
                         (db,)).fetchone()[0]
    assert left == 0


def test_progress_is_reported_per_table(repo_and_source):
    repo, source = repo_and_source
    seen: dict[str, list[int]] = {}
    repo.commit(source, "first", "t", progress=lambda t, n: seen.setdefault(t, []).append(n))
    assert seen["public.a"][-1] == 20000 and len(seen["public.a"]) > 1 and seen["public.a"] == sorted(seen["public.a"])
    assert seen["public.b"] == [10]


def test_a_timeout_cancels_the_capture_and_publishes_nothing(repo_and_source):
    repo, source = repo_and_source
    with pytest.raises(psycopg.errors.QueryCanceled):
        repo.commit(source, "too slow", "t", timeout="1ms")
    assert_nothing_happened(repo, source, "QueryCanceled")


def test_cancelling_from_another_session_mid_capture(repo_and_source):
    """Deterministic (4f, F1): another session holds a lock on table b, so the capture (already inside
    its snapshot transaction: it waits on b while reading the schema, because some of PostgreSQL's
    definition functions open the table) is visibly WAITING inside PostgreSQL; only then is it cancelled.  (The first version
    cancelled when the first chunk was cut, and lost the race whenever PostgreSQL had already sent
    the whole table into the client's buffer: nothing was left to cancel.)"""
    repo, source = repo_and_source
    db = conninfo_to_dict(source)["dbname"]
    seen: dict[str, int] = {}
    cancelled = threading.Event()
    with connect(source) as locker:
        locker.execute("LOCK TABLE b IN ACCESS EXCLUSIVE MODE")          # held until this block ends
        me = locker.execute("SELECT pg_backend_pid()").fetchone()[0]

        def cancel_when_waiting() -> None:
            with psycopg.connect(ADMIN_DSN, autocommit=True) as c:
                for _ in range(600):                                     # up to 60 s
                    row = c.execute("SELECT pid FROM pg_stat_activity WHERE datname = %s AND pid <> %s "
                                    "AND wait_event_type = 'Lock'", (db, me)).fetchone()
                    if row:
                        c.execute("SELECT pg_cancel_backend(%s)", (row[0],))
                        cancelled.set()
                        return
                    time.sleep(0.1)
        watcher = threading.Thread(target=cancel_when_waiting)
        watcher.start()
        try:
            with pytest.raises(psycopg.errors.QueryCanceled):
                repo.commit(source, "cancelled", "t", progress=lambda t, n: seen.__setitem__(t, n))
        finally:
            watcher.join()
    assert cancelled.is_set() and "public.b" not in seen                 # cancelled while waiting, mid-capture
    assert_nothing_happened(repo, source, "QueryCanceled")


def test_ctrl_c_is_safe(repo_and_source):
    repo, source = repo_and_source

    def ctrl_c(table, rows):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        repo.commit(source, "interrupted", "t", progress=ctrl_c)
    assert_nothing_happened(repo, source, "KeyboardInterrupt")
    assert repo.commit(source, "after", "t").parent is None           # and the next commit just works


def test_a_slow_capture_warns_about_vacuum(repo_and_source):
    repo, source = repo_and_source
    with connect(source) as c:
        r = snapshot(c, repo.store, slow_after=0.0)
    assert any("VACUUM" in w for w in r.warnings)
