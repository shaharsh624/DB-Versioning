"""4f speed-ups (decision 53): reuse unchanged chunks without opening them, doctor checks each
object once, the in-place reload rebuilds keys and indexes like a restore."""
from __future__ import annotations

import dataclasses
from collections import Counter

import pytest

from pgv.core.doctor import doctor
from datetime import datetime, timezone

from pgv.core.manifest import ChunkRef, Commit, decode_manifest, encode_commit, encode_manifest
from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.restorer import load_commit, restore
from pgv.core.reset import reset_database
from pgv.core.verify import verify_commit
from pgv.errors import DataIntegrityError, NothingToCommitError
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from pgv.storage.object_store import ObjectKind
from tests.integration.oracle import full_state
from tests.integration.test_snapshot_restore import publish, run, take

SCHEMA = """
CREATE TABLE big (id int PRIMARY KEY, pad text NOT NULL UNIQUE, n int CHECK (n >= 0));
CREATE INDEX big_n ON big (n);
INSERT INTO big SELECT i, 'row ' || i || repeat('x', 150), i % 7 FROM generate_series(1, 40000) i;
"""


class CountingStore(LocalObjectStore):
    """Observes which objects are READ (a spy: it does not change what the store does)."""

    def __init__(self, root) -> None:
        super().__init__(root)
        self.reads: Counter = Counter()

    def get(self, hash, kind):
        self.reads[(hash, ObjectKind(kind))] += 1
        return super().get(hash, kind)

    def chunk_reads(self) -> set[str]:
        return {h for (h, k) in self.reads if k == ObjectKind.CHUNK}


@pytest.fixture
def store(tmp_path):
    return CountingStore(tmp_path / "objects")


@pytest.fixture
def src(create_database):
    dsn = create_database("pgv_fast")
    run(dsn, SCHEMA)
    return dsn


def test_unchanged_chunks_are_reused_without_being_opened(src, store):
    r1 = take(src, store)
    assert b"pgv-manifest/3" in encode_manifest(r1.manifest)
    chunks = r1.manifest.tables["public.big"].chunks
    assert len(chunks) > 3 and all(c.digest for c in chunks)
    run(src, "UPDATE big SET n = 99 WHERE id = 20000")
    store.reads.clear()
    r2 = take(src, store, parent=r1.manifest)
    changed = {c.hash for c in r2.manifest.tables["public.big"].chunks} - {c.hash for c in chunks}
    old_of_changed = {c.hash for c in chunks} - {c.hash for c in r2.manifest.tables["public.big"].chunks}
    assert len(changed) == 1 and store.chunk_reads() == old_of_changed      # ONLY the changed range was opened
    assert r2.tables["public.big"].reused_unread == len(chunks) - 1
    assert r2.tables["public.big"].updated == 1
    target_store_restore = take(src, store, parent=r2.manifest)              # and a third capture reads nothing
    assert target_store_restore.objects_written == 0


def test_the_first_commit_after_upgrading_still_says_nothing_to_commit(src, create_database, tmp_path):
    repo = Repository.init(MetadataStore(create_database("pgv_fast_meta")), LocalObjectStore(tmp_path / "o"),
                           "fast", src)[0]
    c1 = repo.commit(src, "first", "t").commit
    # publish the same state again, stored as an OLD pgv wrote it: no row digests, manifest format 1
    loaded = load_commit(repo.store, c1)
    old = dataclasses.replace(loaded.manifest, tables={
        n: dataclasses.replace(t, chunks=tuple(ChunkRef(c.bucket, c.hash, c.rows) for c in t.chunks))
        for n, t in loaded.manifest.tables.items()})
    blob = encode_manifest(old)
    assert b"pgv-manifest/1" in blob
    m = repo.store.put(ObjectKind.MANIFEST, blob).hash
    commit = Commit((c1,), m, "as an old pgv", "t", datetime.now(timezone.utc), loaded.commit.pg_major)
    c2 = repo.store.put(ObjectKind.COMMIT, encode_commit(commit)).hash
    repo.meta.publish(repo.id, c2, commit, "main", expected=c1)
    with pytest.raises(NothingToCommitError):          # same rows, only the manifest format differs
        repo.commit(src, "after upgrading", "t")


def test_a_chunk_whose_rows_do_not_match_its_digest_is_refused(src, store, create_database):
    r1 = take(src, store)
    first = r1.manifest.tables["public.big"].chunks[0]
    lie = dataclasses.replace(first, digest="0" * 64)
    bad = dataclasses.replace(r1.manifest, tables={"public.big": dataclasses.replace(
        r1.manifest.tables["public.big"], chunks=(lie,) + r1.manifest.tables["public.big"].chunks[1:])})
    c = publish(store, bad)
    assert any("digest" in p for p in verify_commit(store, c).problems)
    with connect(create_database("pgv_fast_t")) as conn, pytest.raises(DataIntegrityError, match="digest"):
        restore(store, c, conn)
    assert decode_manifest(encode_manifest(bad)) == bad


def test_doctor_reads_each_chunk_once_across_the_history(create_database, tmp_path):
    src = create_database("pgv_fast_doc")
    run(src, SCHEMA)
    store = CountingStore(tmp_path / "doc")
    repo = Repository.init(MetadataStore(create_database("pgv_fast_doc_meta")), store, "doc", src)[0]
    for i in range(6):                                   # six commits that share most chunks
        run(src, f"UPDATE big SET n = {i} WHERE id = {1 + i * 5000}")
        repo.commit(src, f"c{i}", "t")
    store.reads.clear()
    report = doctor(repo, None)
    assert not report.findings
    assert max(n for (h, k), n in store.reads.items() if k == ObjectKind.CHUNK) == 1


def test_reload_rebuilds_keys_and_indexes_and_falls_back_when_a_view_needs_the_key(src, store, create_database):
    r1 = take(src, store)
    c1 = publish(store, r1)
    target = create_database("pgv_fast_r")
    with connect(target) as conn:
        restore(store, c1, conn)
    run(target, "UPDATE big SET n = 5 WHERE id < 100")
    with connect(target) as conn:
        assert reset_database(store, c1, conn).mode == "reload"      # verifies data AND re-captured schema
    assert full_state(target) == full_state(src)
    # a view that relies on the primary key (GROUP BY id): PostgreSQL will not let the key be dropped
    run(src, "CREATE VIEW per_id AS SELECT id, pad FROM big GROUP BY id")
    r2 = take(src, store, parent=r1.manifest)
    c2 = publish(store, r2)
    with connect(target) as conn:
        reset_database(store, c2, conn)                               # rebuild (schema changed)
    run(target, "UPDATE big SET n = 6 WHERE id < 100")
    with connect(target) as conn:
        assert reset_database(store, c2, conn).mode == "reload"      # the slower path, same result
    assert full_state(target) == full_state(src)
