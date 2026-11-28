"""`doctor` finds planted crash leftovers and repairs only the safe ones (Phase 4a, decision 39)."""
from __future__ import annotations

import os
import time
from datetime import timedelta

import psycopg
import pytest
from psycopg import sql

from pgv.core.doctor import doctor
from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.worktrees import Workspace, database_name_for
from pgv.postgres.connection import connect, drop_database
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN


def run(dsn: str, statement: str) -> None:
    with connect(dsn) as c:
        c.execute(statement)
        c.commit()


@pytest.fixture
def ws(create_database, databases, tmp_path):
    source = create_database("pgv_doc")
    run(source, "CREATE TABLE t (id serial PRIMARY KEY, v text); INSERT INTO t (v) SELECT 'v' FROM generate_series(1, 500)")
    repo = Repository.init(MetadataStore(create_database("pgv_doc_meta")), LocalObjectStore(tmp_path / "o"),
                           "doc", source)[0]
    databases.created += [database_name_for("doc", "feature"), "doc_merge_leftover"]
    w = Workspace(repo, source)
    w.commit("main", "base", "t")
    return w


def kinds(report) -> list[str]:
    return sorted(f.kind for f in report.findings)


def test_a_healthy_repository_has_no_findings(ws):
    assert doctor(ws.repo, ws).findings == []


def test_planted_leftovers_are_found_and_only_safe_ones_repaired(ws):
    repo, meta, store = ws.repo, ws.repo.meta, ws.repo.store
    # 1. an operation whose process died (journal row without its lock), and one that is alive
    dead = meta.start_operation(repo.id, "commit", "branch=main")
    live = meta.start_operation(repo.id, "commit", "branch=main")
    # 2. a scratch database recorded by a merge that died
    with psycopg.connect(ADMIN_DSN, autocommit=True) as c:
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier("doc_merge_leftover")))
    meta.set_operation_detail(dead, "branch=main scratch=doc_merge_leftover")
    # 3. temporary files: one old, one fresh (a write that may still be running)
    folder = store.objects / "ab"
    folder.mkdir(exist_ok=True)
    old_tmp, new_tmp = folder / ".tmp-old", folder / ".tmp-new"
    old_tmp.write_bytes(b"x"), new_tmp.write_bytes(b"x")
    os.utime(old_tmp, (time.time() - 3 * 86400,) * 2)
    # 4. a working database that vanished
    feature, _ = ws.checkout("feature", create=True, from_ref="main")
    drop_database(ADMIN_DSN, feature.database)
    # 5. a stale worktree (main moved elsewhere) and 6. a damaged object
    other = ws.repo.commit(ws.dsn(ws.worktree("main")), "elsewhere", "t", "main", allow_empty=True).commit
    from pgv.core.diff import commit_side
    victim = commit_side(store, other).manifest.tables["public.t"].chunks[0].hash      # a chunk, on purpose
    raw = bytearray(store.path_for(victim).read_bytes())
    raw[len(raw) // 2] ^= 1
    store.path_for(victim).write_bytes(bytes(raw))

    with meta.operation_locks(live, gc_shared=False):           # `live` really is running
        found = doctor(repo, ws)
        assert set(kinds(found)) == {"abandoned operation", "leftover scratch database", "temporary file",
                                     "broken worktree", "stale worktree", "damaged object"}
        assert sum(f.kind == "abandoned operation" for f in found.findings) == 1     # not the live one
        assert sum(f.kind == "temporary file" for f in found.findings) == 1          # not the fresh one
        assert found.damaged

        fixed = doctor(repo, ws, repair=True)
    repaired = sorted(f.kind for f in fixed.findings if f.repaired)
    assert repaired == ["abandoned operation", "leftover scratch database", "temporary file"]
    # (the damaged chunk is used by two reachable commits, so it is reported once for each)
    assert {f.kind for f in fixed.unresolved} == {"broken worktree", "damaged object", "stale worktree"}
    statuses = {o.id: o.status for o in meta.operations(repo.id)}
    assert statuses[dead] == "failed" and statuses[live] == "running"
    assert not old_tmp.exists() and new_tmp.exists()
    with psycopg.connect(ADMIN_DSN) as c:
        assert c.execute("SELECT count(*) FROM pg_database WHERE datname = 'doc_merge_leftover'").fetchone() == (0,)
    # repairs stick: the repaired operation is not reported again.  (`live` IS reported now: its lock
    # was released when the block above ended, exactly like a process that died mid-operation.)
    later = [f.detail for f in doctor(repo, ws, check_objects=False).findings if f.kind == "abandoned operation"]
    assert not any(f"#{dead} " in d for d in later) and any(f"#{live} " in d for d in later)


def test_a_damaged_commit_object_is_reported_not_fatal(ws):
    """doctor walks history through commit objects; one it cannot read is a finding, not a crash."""
    head = ws.repo.head("main")
    path = ws.repo.store.path_for(head)
    raw = bytearray(path.read_bytes())
    raw[len(raw) // 2] ^= 1
    path.write_bytes(bytes(raw))
    found = doctor(ws.repo, ws)
    assert any(f.kind == "damaged object" and head[:12] in f.detail and "cannot be read" in f.detail
               for f in found.findings), found.findings
