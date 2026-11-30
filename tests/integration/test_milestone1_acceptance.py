"""Milestone 1 acceptance tests (docs/PHASE1_SPEC.md, "Milestone 1 acceptance tests").

Each test is numbered after the spec item it proves.  Results are judged with
tests/integration/oracle.py, which does NOT use pgv's own capture or
comparison code.  No test assumes how many chunks a table has: they assert
behaviour (which chunks changed, which objects were written) instead.
"""
from __future__ import annotations

import logging
import threading
import zlib
from collections import Counter

import pytest
from psycopg.conninfo import conninfo_to_dict

from pgv.core.chunks import decode_chunk
from pgv.core.manifest import decode_commit, decode_manifest
from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.restorer import restore
from pgv.errors import (
    BranchMovedError, ObjectCorruptError, ObjectNotFoundError, RestoreTargetNotEmptyError, UnsupportedSchemaError,
)
from pgv.postgres.connection import connect, mask_dsn
from pgv.storage.local import LocalObjectStore
from pgv.storage.object_store import ObjectKind
from tests.conftest import ADMIN_DSN
from tests.integration.oracle import data_fingerprint, full_state, probe
from tests.integration.test_repository import FailingStore

MARKER = "ROWDATA-acceptance-91c2"

ACME = rf"""
CREATE TYPE status AS ENUM ('new', 'active', 'gone');
CREATE SEQUENCE invoice_no START 1000;
CREATE SEQUENCE unused_seq START 50;
CREATE TABLE dept (
    id        serial PRIMARY KEY,
    name      text NOT NULL,
    head_id   bigint,
    parent_id int REFERENCES dept (id));                                 -- self-reference
CREATE TABLE staff (
    id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    dept_id int NOT NULL REFERENCES dept (id) DEFERRABLE INITIALLY DEFERRED,
    email   text NOT NULL,
    status  status NOT NULL DEFAULT 'new',
    salary  numeric(12,2) CHECK (salary >= 0),
    tags    text[], born date, seen timestamptz, wake time, tz timetz, dur interval,
    ratio   float8, small float4, flag bool, photo bytea, prefs jsonb, raw json, ext uuid,
    code    char(3), nick varchar(10), n2 smallint, n8 bigint, note text);
ALTER TABLE dept ADD CONSTRAINT dept_head_fk FOREIGN KEY (head_id) REFERENCES staff (id);   -- cycle
CREATE UNIQUE INDEX staff_email_lower ON staff (lower(email));
CREATE INDEX staff_status_partial ON staff (status) WHERE status <> 'gone';
CREATE TABLE invoice (
    id       int PRIMARY KEY DEFAULT nextval('invoice_no'),
    staff_id bigint REFERENCES staff ON DELETE CASCADE,
    amount   numeric NOT NULL CHECK (amount <> 0),
    note     text);

INSERT INTO dept (name, parent_id) VALUES ('Root', NULL), ('R&D', 1), ('Sales', 1), ('Ops', 2), ('Legal', NULL);
INSERT INTO staff (dept_id, email, status, salary, tags, born, seen, wake, tz, dur, ratio, small, flag,
                   photo, prefs, raw, ext, code, nick, n2, n8, note)
SELECT 1 + i % 5, 'user' || i || '@acme.test', (ARRAY['new', 'active', 'gone'])[1 + i % 3]::status,
       CASE WHEN i % 10 = 0 THEN NULL ELSE (i * 13.37)::numeric(12,2) END,
       CASE WHEN i % 7 = 0 THEN NULL ELSE ARRAY['t' || i, E'tab\there', NULL, ''] END,
       DATE '1960-01-01' + i, TIMESTAMPTZ '2024-03-31 01:30:00+02' + i * interval '37 minutes',
       TIME '00:00' + i * interval '1 second', TIMETZ '12:00+05:30',
       make_interval(days => i, secs => i / 3.0),
       CASE i % 5 WHEN 0 THEN 'NaN'::float8 WHEN 1 THEN '-Infinity'::float8 WHEN 2 THEN '-0'::float8
                  ELSE i / 7.0 END,
       (i / 3.0)::float4, i % 2 = 0,
       CASE WHEN i % 4 = 0 THEN NULL ELSE decode(md5(i::text), 'hex') END,
       jsonb_build_object('i', i, 'k', E'line\nbreak \\ quote"', 'u', 'café \U0001F600'),
       ('{{"b": 1, "a": ' || i || '}}')::json,
       md5(i::text)::uuid, 'ab', left('nick' || i, 10), (i % 30000)::smallint, i::bigint * 1000000000,
       '{MARKER}-' || i
FROM generate_series(1, 3000) i;
UPDATE dept SET head_id = id * 10;
INSERT INTO invoice (staff_id, amount, note)
SELECT 1 + i % 3000, (i % 97 + 1) * 1.5, CASE WHEN i % 3 = 0 THEN NULL ELSE 'n' || i END
FROM generate_series(1, 5000) i;
DELETE FROM invoice WHERE id = (SELECT max(id) FROM invoice);          -- sequence ends ahead of max key
SELECT nextval('invoice_no');                                          -- a burnt value
"""

PROBES = [
    "INSERT INTO dept (name) VALUES ('probe') RETURNING id",
    "INSERT INTO staff (dept_id, email) VALUES (1, 'probe@acme.test') RETURNING id, status::text",
    "INSERT INTO staff (dept_id, email) VALUES (1, 'USER1@ACME.TEST')",            # unique expression index
    "INSERT INTO staff (id, dept_id, email) VALUES (1, 1, 'x@y')",                 # GENERATED ALWAYS
    "INSERT INTO staff (dept_id, email, salary) VALUES (1, 'neg@y', -1)",          # CHECK
    "INSERT INTO staff (dept_id, email, status) VALUES (1, 'st@y', 'weird')",      # enum
    "INSERT INTO staff (dept_id, email) VALUES (NULL, 'nn@y')",                     # NOT NULL
    "INSERT INTO invoice (staff_id, amount) VALUES (999999, 1)",                    # FK
    "INSERT INTO invoice (staff_id, amount) VALUES (NULL, 0)",                      # CHECK amount <> 0
    "INSERT INTO invoice (staff_id, amount) VALUES (NULL, 5) RETURNING id",         # next invoice number
    "SELECT nextval('unused_seq')",
    "INSERT INTO staff (dept_id, email) VALUES (99, 'deferred@y'); SET CONSTRAINTS ALL IMMEDIATE",  # deferred FK
    "DELETE FROM staff WHERE id = 10",                                              # is dept 1's head: FK
    "DELETE FROM staff WHERE id = 11",                                              # cascades to invoices
    "SELECT count(*) FROM invoice",
    "SELECT id, email FROM staff ORDER BY id DESC LIMIT 3",
    "SELECT name FROM dept WHERE parent_id IS NOT NULL ORDER BY id",
    "SELECT enum_range(NULL::status)::text",
    "SELECT ratio::text, small::text, dur::text FROM staff WHERE id IN (5, 6, 7, 8) ORDER BY id",
]
EXPECTED_ERRORS = {2: "23505", 3: "428C9", 4: "23514", 5: "22P02", 6: "23502", 7: "23503", 8: "23514",
                   11: "23503", 12: "23503"}


@pytest.fixture
def source(create_database) -> str:
    dsn = create_database("pgv_acme")
    with connect(dsn) as c:
        c.execute(ACME)
        c.commit()
    return dsn


@pytest.fixture
def store(tmp_path) -> LocalObjectStore:
    return LocalObjectStore(tmp_path / "objects")


@pytest.fixture
def meta(create_database) -> MetadataStore:
    return MetadataStore(create_database("pgv_meta"))


@pytest.fixture
def repo(meta, store, source) -> Repository:
    return Repository.init(meta, store, "acme", source)[0]


def run(dsn: str, statement: str) -> None:
    with connect(dsn) as c:
        c.execute(statement)
        c.commit()


def objects_by_kind(store: LocalObjectStore) -> dict[str, set[str]]:
    """Read the store's files directly (not through pgv's store code)."""
    out: dict[str, set[str]] = {}
    for p in store.objects.glob("*/*"):
        if p.name.startswith("."):
            continue
        kind = zlib.decompress(p.read_bytes()).split(b"\n", 1)[0].decode()
        out.setdefault(kind, set()).add(p.parent.name + p.name)
    return out


def new_objects(before: dict[str, set[str]], after: dict[str, set[str]]) -> Counter:
    return Counter({k: len(after.get(k, set()) - before.get(k, set())) for k in after
                    if after.get(k, set()) - before.get(k, set())})


def manifest_of(store, commit: str):
    return decode_manifest(store.get(decode_commit(store.get(commit, ObjectKind.COMMIT)).manifest,
                                     ObjectKind.MANIFEST))


def identities(store, commit: str, table: str) -> dict[int, object]:
    out = {}
    for ref in manifest_of(store, commit).tables[table].chunks:
        c = decode_chunk(store.get(ref.hash, ObjectKind.CHUNK))
        out.update(zip(c.keys, c.uuids))
    return out


def public_relations(dsn: str) -> int:
    with connect(dsn) as c:
        return c.execute("SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace").fetchone()[0]


# -- 1 --------------------------------------------------------------------------------

def test_1_restore_equals_source_and_behaves_the_same(repo, source, create_database):
    commit = repo.commit(source, "baseline", "tester").commit
    target = create_database("pgv_target")
    res = repo.restore(commit, target)
    assert res.rows == 5 + 3000 + 4999 and res.warnings == []
    src_state, dst_state = full_state(source), full_state(target)
    assert dst_state[0] == src_state[0]              # every row (server-side md5 of record text)
    assert dst_state[1] == src_state[1]              # schema (information_schema / pg_indexes / pg_sequences)
    assert dst_state[2] == src_state[2]              # sequence states
    assert src_state[0]["staff"][0] == 3000 and src_state[0]["invoice"][0] == 4999
    src_probes, dst_probes = probe(source, PROBES), probe(target, PROBES)
    assert dst_probes == src_probes                  # same results, same next ids, same errors
    for i, code in EXPECTED_ERRORS.items():          # and the probes really exercise what they claim
        assert src_probes[i] == ("error", code), (i, PROBES[i], src_probes[i])
    # invoice_no: 1000..5999 used by the 5000 rows, 6000 burnt by nextval(); the two FAILED inserts
    # above (probes 7 and 8) still consumed 6001 and 6002, because sequences never roll back.
    assert src_probes[9] == ("ok", [(6003,)])


# -- 2 --------------------------------------------------------------------------------

def test_2_storage_is_shared_and_only_touched_chunks_are_written(repo, source, store):
    c1 = repo.commit(source, "baseline", "tester").commit
    s1 = objects_by_kind(store)
    c2 = repo.commit(source, "no change", "tester", allow_empty=True).commit
    s2 = objects_by_kind(store)
    assert new_objects(s1, s2) == Counter({"commit": 1})          # every chunk and the manifest shared
    assert decode_commit(store.get(c1, ObjectKind.COMMIT)).manifest == \
        decode_commit(store.get(c2, ObjectKind.COMMIT)).manifest

    run(source, "UPDATE staff SET salary = 1 WHERE id = 1500")
    c3 = repo.commit(source, "one row", "tester").commit
    s3 = objects_by_kind(store)
    assert new_objects(s2, s3) == Counter({"chunk": 1, "manifest": 1, "commit": 1})

    m3 = manifest_of(store, c3)
    run(source, "INSERT INTO staff (dept_id, email) SELECT 1, 'new' || i || '@acme.test' "
                "FROM generate_series(1, 400) i")
    c4 = repo.commit(source, "append", "tester").commit
    m4 = manifest_of(store, c4)
    old = {c.bucket: c.hash for c in m3.tables["public.staff"].chunks}
    new = {c.bucket: c.hash for c in m4.tables["public.staff"].chunks}
    tail = max(old)
    assert all(new[b] == h for b, h in old.items() if b < tail)  # nothing before the tail rewritten
    assert {b for b in new if new[b] != old.get(b)} <= {b for b in new if b >= tail}
    for t in ("public.dept", "public.invoice"):
        assert m4.tables[t] == m3.tables[t]
    before, after = identities(store, c3, "public.staff"), identities(store, c4, "public.staff")
    assert all(after[k] == u for k, u in before.items())          # surviving rows keep record UUIDs
    assert len(set(after.values())) == len(after) == 3400


# -- 3 --------------------------------------------------------------------------------

class RecordingStore:
    def __init__(self, inner):
        self.inner, self.read = inner, set()

    def get(self, h, kind):
        self.read.add(h)
        return self.inner.get(h, kind)

    def put(self, kind, payload):
        return self.inner.put(kind, payload)

    def exists(self, h):
        return self.inner.exists(h)


def test_3_every_historical_commit_restores_exactly_from_its_own_objects(repo, source, store, create_database):
    history: list[tuple[str, tuple]] = []

    def commit(msg: str) -> None:
        h = repo.commit(source, msg, "tester").commit
        history.append((h, full_state(source)))

    commit("baseline")
    run(source, "UPDATE staff SET status = 'gone' WHERE id % 50 = 0; DELETE FROM invoice WHERE id % 9 = 0")
    commit("updates and deletes")
    run(source, "ALTER TABLE invoice ADD COLUMN paid bool NOT NULL DEFAULT false; "
                "CREATE INDEX invoice_paid ON invoice (paid)")
    commit("schema change")
    run(source, "INSERT INTO invoice (staff_id, amount, paid) SELECT 1, 2, true FROM generate_series(1, 300); "
                "UPDATE dept SET name = 'Renamed' WHERE id = 3")
    commit("inserts")
    assert len({h for h, _ in history}) == 4

    for commit_hash, expected in history:
        rec = RecordingStore(store)
        target = create_database("pgv_hist")
        with connect(target) as c:
            restore(rec, commit_hash, c)
        assert full_state(target) == expected
        commit_obj = decode_commit(store.get(commit_hash, ObjectKind.COMMIT))
        own = {commit_hash, commit_obj.manifest} | manifest_of(store, commit_hash).referenced_objects()
        assert rec.read <= own                                    # nothing of any other commit was opened
        assert not (rec.read & ({h for h, _ in history} - {commit_hash}))

    # Restore with ONLY the object store: a brand-new, empty metadata database and a fresh store object.
    fresh_meta = MetadataStore(create_database("pgv_meta_new"))
    fresh_meta.migrate()
    assert fresh_meta.repository_names() == []
    fresh_store = LocalObjectStore(store.root)
    target = create_database("pgv_from_objects")
    with connect(target) as c:
        restore(fresh_store, history[1][0], c)
    assert full_state(target) == history[1][1]


# -- 4 --------------------------------------------------------------------------------

def test_4a_disk_failure_on_the_second_chunk_write(meta, store, source):
    repo = Repository.init(meta, FailingStore(store, fail_on_chunk=2), "acme", source)[0]
    with pytest.raises(OSError):
        repo.commit(source, "baseline", "tester")
    assert repo.head() is None and store.temp_files() == []
    retry = repo.commit(source, "baseline", "tester")
    assert repo.head() == retry.commit and repo.verify("main").ok


def test_4b_failure_right_before_publish(repo, source, store):
    first = repo.commit(source, "baseline", "tester").commit
    run(source, "UPDATE staff SET note = 'changed' WHERE id = 1")

    def power_cut():
        raise KeyboardInterrupt("simulated: process killed just before publishing")
    with pytest.raises(KeyboardInterrupt):
        repo.commit(source, "second", "tester", _before_publish=power_cut)
    assert repo.head() == first
    assert [h for h, _ in repo.log()] == [first]
    retry = repo.commit(source, "second", "tester")
    assert retry.parent == first and store.temp_files() == []


def test_4c_two_writers_really_racing(meta, store, source, databases):
    """Two threads, two working databases, one branch.  A barrier releases
    both at the moment of publishing: exactly one may win."""
    a = Repository.init(meta, store, "acme", source)[0]
    base = a.commit(source, "baseline", "tester").commit
    other = databases.clone(source)
    run(source, "UPDATE staff SET note = 'by A' WHERE id = 1")
    run(other, "UPDATE staff SET note = 'by B' WHERE id = 2")
    b = Repository.open(meta, LocalObjectStore(store.root), "acme")
    barrier = threading.Barrier(2, timeout=120)
    outcome: dict[str, object] = {}

    def writer(name, repo, dsn):
        try:
            outcome[name] = repo.commit(dsn, f"by {name}", name, _before_publish=barrier.wait).commit
        except BaseException as exc:
            outcome[name] = exc
    threads = [threading.Thread(target=writer, args=("A", a, source)),
               threading.Thread(target=writer, args=("B", b, other))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [n for n, v in outcome.items() if isinstance(v, str)]
    losers = [n for n, v in outcome.items() if isinstance(v, BranchMovedError)]
    assert len(winners) == 1 and len(losers) == 1, outcome
    assert a.head() == outcome[winners[0]]
    assert [h for h, _ in a.log()] == [outcome[winners[0]], base]
    loser_dsn = source if losers[0] == "A" else other
    retry = (a if losers[0] == "A" else b).commit(loser_dsn, "retry", losers[0])
    assert retry.parent == outcome[winners[0]] and store.temp_files() == []


# -- 5 --------------------------------------------------------------------------------

def _tamper(store: LocalObjectStore, victim: str, how: str, donor: str) -> type[Exception]:
    path = store.path_for(victim)
    if how == "flipped byte":
        raw = bytearray(path.read_bytes())
        raw[len(raw) // 2] ^= 0x10
        path.write_bytes(bytes(raw))
        return ObjectCorruptError
    if how == "forged chunk":      # a perfectly valid chunk object, just not the one with this name
        path.write_bytes(zlib.compress(b"chunk\n" + store.get(donor, ObjectKind.CHUNK), 1))
        return ObjectCorruptError
    path.unlink()
    return ObjectNotFoundError


@pytest.mark.parametrize("how", ["flipped byte", "forged chunk", "missing object"])
def test_5_tampering_is_detected_and_restore_leaves_target_empty(repo, source, store, create_database, how):
    commit = repo.commit(source, "baseline", "tester").commit
    chunks = manifest_of(store, commit).tables["public.staff"].chunks
    victim, donor = chunks[len(chunks) // 2].hash, chunks[0].hash
    error = _tamper(store, victim, how, donor)
    report = repo.verify(commit)
    assert not report.ok and any(victim[:12] in p for p in report.problems), report.problems
    target = create_database("pgv_tampered")
    with pytest.raises(error):
        repo.restore(commit, target)
    assert public_relations(target) == 0 and data_fingerprint(target) == {}


# -- 6 --------------------------------------------------------------------------------

def test_6a_restore_refuses_a_non_empty_target(repo, source, create_database):
    commit = repo.commit(source, "baseline", "tester").commit
    target = create_database("pgv_busy")
    run(target, "CREATE TABLE precious (id int PRIMARY KEY); INSERT INTO precious VALUES (42)")
    before = data_fingerprint(target)
    with pytest.raises(RestoreTargetNotEmptyError):
        repo.restore(commit, target)
    assert data_fingerprint(target) == before


def test_6b_unsupported_database_is_refused_and_init_leaves_nothing(meta, store, create_database):
    bad = create_database("pgv_bad")
    run(bad, "CREATE TABLE ok (id int PRIMARY KEY); CREATE TABLE nokey (a int); "
             "CREATE TABLE m (id int PRIMARY KEY, doc tsvector); CREATE TYPE pair AS (a int, b point)")
    with pytest.raises(UnsupportedSchemaError) as exc:
        Repository.init(meta, store, "bad", bad)
    assert len(exc.value.problems) == 3
    assert meta.repository_names() == [] and objects_by_kind(store) == {}


def test_6c_commits_record_the_server_major_version(repo, source, store):
    commit = repo.commit(source, "baseline", "tester").commit
    with connect(source) as c:
        major = int(c.execute("SHOW server_version_num").fetchone()[0]) // 10000
    assert decode_commit(store.get(commit, ObjectKind.COMMIT)).pg_major == major


def test_6d_logs_contain_no_passwords_or_row_data(meta, store, source, create_database, caplog):
    password = conninfo_to_dict(ADMIN_DSN).get("password")
    caplog.set_level(logging.DEBUG)                            # every logger, every level
    repo = Repository.init(meta, store, "acme", source)[0]
    commit = repo.commit(source, "baseline", "tester").commit
    run(source, "UPDATE staff SET note = repeat('x', 100000) WHERE id = 7")
    with pytest.raises(Exception):
        repo.commit(source, "too big", "tester", max_chunk_bytes=50_000)
    repo.restore(commit, create_database("pgv_logs"))
    busy = create_database("pgv_logs_busy")
    run(busy, "CREATE TABLE x (id int)")
    with pytest.raises(RestoreTargetNotEmptyError):
        repo.restore(commit, busy)
    journal = " ".join(f"{o.kind} {o.status} {o.detail} {o.error}" for o in meta.operations(repo.id))
    everything = caplog.text + " " + journal
    assert "pgv" in caplog.text                                 # logging really was captured
    assert MARKER not in everything and "acme.test" not in everything
    # (the test password is "pgv", the same word as the user and logger name, so look for it
    #  where a connection string would carry it rather than anywhere at all)
    assert "password=***" in mask_dsn(ADMIN_DSN)
    if password:
        assert f"password={password}" not in mask_dsn(ADMIN_DSN)
        assert f":{password}@" not in everything and f"password={password}" not in everything
