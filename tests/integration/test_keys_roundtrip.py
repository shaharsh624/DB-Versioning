"""UUID, text and composite primary keys through commit, restore, verify and diff (Phase 4c)."""
from __future__ import annotations

import dataclasses
import uuid

import pytest

from pgv.core.chunks import Chunk, decode_chunk, encode_chunk
from pgv.core.diff import commit_side, diff
from pgv.core.manifest import ChunkRef
from pgv.core.manifest import encode_manifest
from pgv.core.restorer import restore
from pgv.core.verify import verify_commit
from pgv.postgres.connection import connect
from pgv.storage.local import LocalObjectStore
from pgv.storage.object_store import ObjectKind
from tests.integration.oracle import full_state
from tests.integration.test_snapshot_restore import identities, publish, run, take

SCHEMA = r"""
CREATE TABLE account (id uuid PRIMARY KEY, name text NOT NULL);
CREATE TABLE country (code text PRIMARY KEY, name text NOT NULL);
CREATE TABLE price (country text REFERENCES country, sku text, valid_from date, amount numeric(10,2) NOT NULL,
                    PRIMARY KEY (country, sku, valid_from));
CREATE TABLE line (id bigserial PRIMARY KEY, account_id uuid NOT NULL REFERENCES account,
                   country text NOT NULL, sku text NOT NULL, valid_from date NOT NULL,
                   FOREIGN KEY (country, sku, valid_from) REFERENCES price);
INSERT INTO account SELECT md5('a' || i)::uuid, 'Account ' || i FROM generate_series(1, 3000) i;
INSERT INTO country VALUES ('IN', 'India'), ('NO', 'Norway'), (E'odd\tcode', 'Tab'), (E'back\\slash', 'Backslash'),
                           ('', 'Empty'), ('é', 'Accent');
INSERT INTO price SELECT c.code, 'sku' || i, DATE '2024-01-01' + i % 30, i * 1.25
  FROM country c, generate_series(1, 400) i;
INSERT INTO line (account_id, country, sku, valid_from)
  SELECT md5('a' || (1 + i % 3000))::uuid, 'IN', 'sku' || (1 + i % 400), DATE '2024-01-01' + (1 + i % 400) % 30
  FROM generate_series(1, 2000) i;
"""


@pytest.fixture
def store(tmp_path):
    return LocalObjectStore(tmp_path / "objects")


@pytest.fixture
def db(create_database):
    dsn = create_database("pgv_keys")
    run(dsn, SCHEMA)
    return dsn


def test_commit_restore_and_verify_with_every_key_kind(db, store, create_database):
    r1 = take(db, store)
    kinds = {t: e.key_kind for t, e in r1.manifest.tables.items()}
    assert kinds == {"public.account": "uuid", "public.country": "hash", "public.price": "hash", "public.line": "int"}
    assert b"pgv-manifest/3" in encode_manifest(r1.manifest)          # captures carry row digests (4f)
    c1 = publish(store, r1)
    target = create_database("pgv_keys_t")
    with connect(target) as c:
        restore(store, c1, c)
    assert full_state(target) == full_state(db)                         # independent oracle
    assert verify_commit(store, c1).ok
    acc = identities(store, r1.manifest, "public.account")
    assert all(u == uuid.UUID(k.decode()) for k, u in acc.items())     # uuid keys ARE the identity
    unchanged = take(db, store, parent=r1.manifest)
    assert encode_manifest(unchanged.manifest) == encode_manifest(r1.manifest) and unchanged.objects_written == 0


def test_one_row_changes_touch_one_chunk_and_keep_identities(db, store):
    r1 = take(db, store)
    run(db, "UPDATE price SET amount = 99 WHERE country = 'NO' AND sku = 'sku7';"
            "UPDATE country SET name = 'Tabbed' WHERE code = E'odd\\tcode';"
            "UPDATE account SET name = 'renamed' WHERE id = md5('a5')::uuid")
    r2 = take(db, store, parent=r1.manifest)
    for t in ("public.price", "public.country", "public.account"):
        old = {c.bucket: c.hash for c in r1.manifest.tables[t].chunks}
        new = {c.bucket: c.hash for c in r2.manifest.tables[t].chunks}
        assert len([b for b in new if new[b] != old.get(b)]) == 1, t
        assert r2.tables[t].updated == 1 and r2.tables[t].inserted == 0
        assert identities(store, r1.manifest, t) == identities(store, r2.manifest, t)
    d = diff(commit_side(store, publish(store, r1)), commit_side(store, publish(store, r2)))
    country = d.tables["public.country"]
    assert [(c.new_key, c.columns) for c in country.changed] == [(b"odd\\tcode", (("name", "Tab", "Tabbed"),))]
    assert [c.new_key for c in d.tables["public.price"].changed] == [b"NO\tsku7\t2024-01-08"]


def test_deletes_and_inserts_with_text_keys(db, store):
    r1 = take(db, store)
    run(db, "DELETE FROM price WHERE country = '' ; DELETE FROM country WHERE code = '';"
            "INSERT INTO country VALUES ('ZZ', 'New')")
    r2 = take(db, store, parent=r1.manifest)
    assert r2.tables["public.country"].deleted == 1 and r2.tables["public.country"].inserted == 1
    assert r2.tables["public.price"].deleted == 400
    before, after = identities(store, r1.manifest, "public.price"), identities(store, r2.manifest, "public.price")
    assert all(before[k] == u for k, u in after.items())


def test_time_ordered_uuid_appends_touch_only_the_last_chunks(create_database, store):
    dsn = create_database("pgv_uuid7")
    # version-7-like UUIDs: the first 48 bits are an increasing timestamp
    run(dsn, "CREATE TABLE ev (id uuid PRIMARY KEY, payload text);"
             "INSERT INTO ev SELECT (lpad(to_hex(1000000 + i), 12, '0') || substr(md5(i::text), 1, 20))::uuid, "
             "repeat('p', 100) FROM generate_series(1, 20000) i")
    r1 = take(dsn, store)
    run(dsn, "INSERT INTO ev SELECT (lpad(to_hex(1000000 + i), 12, '0') || substr(md5(i::text), 1, 20))::uuid, "
             "repeat('p', 100) FROM generate_series(20001, 20200) i")
    r2 = take(dsn, store, parent=r1.manifest)
    old = {c.bucket: c.hash for c in r1.manifest.tables["public.ev"].chunks}
    new = {c.bucket: c.hash for c in r2.manifest.tables["public.ev"].chunks}
    changed = sorted(b for b in new if new[b] != old.get(b))
    # only the tail: the last old chunk and new ones after it (no assumption about HOW MANY chunks)
    assert changed and all(b >= max(old) for b in changed) and changed[-1] == max(new)
    assert all(new[b] == h for b, h in old.items() if b < max(old))            # everything earlier untouched
    assert len(new) > 10


def test_verify_refuses_a_uuid_key_filed_under_another_identity(db, store):
    r1 = take(db, store)
    e = r1.manifest.tables["public.account"]
    first = decode_chunk(store.get(e.chunks[0].hash, ObjectKind.CHUNK))
    forged = Chunk((uuid.uuid4(),) + first.uuids[1:], first.keys, first.data)      # same rows, wrong identity
    h = store.put(ObjectKind.CHUNK, encode_chunk(forged)).hash
    chunks = (ChunkRef(e.chunks[0].bucket, h, e.chunks[0].rows),) + e.chunks[1:]
    bad = dataclasses.replace(r1.manifest, tables={**r1.manifest.tables,
                                                   "public.account": dataclasses.replace(e, chunks=chunks)})
    assert verify_commit(store, publish(store, r1)).ok
    assert not verify_commit(store, publish(store, bad)).ok
