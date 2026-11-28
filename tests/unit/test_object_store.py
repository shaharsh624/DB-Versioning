"""Local object store: naming, dedup, integrity checks, crash safety."""
from __future__ import annotations

import hashlib
import os
import zlib

import pytest

from pgv.errors import ObjectCorruptError, ObjectNotFoundError
from pgv.storage import local as local_mod
from pgv.storage.local import LocalObjectStore
from pgv.storage.object_store import ObjectKind, ObjectStore, object_hash


@pytest.fixture
def store(tmp_path) -> LocalObjectStore:
    return LocalObjectStore(tmp_path / "repo")


def all_files(store: LocalObjectStore) -> list[str]:
    return sorted(str(p.relative_to(store.objects)) for p in store.objects.rglob("*") if p.is_file())


def test_satisfies_protocol(store):
    assert isinstance(store, ObjectStore)


def test_round_trip_and_name_is_sha256_of_kind_and_payload(store):
    res = store.put(ObjectKind.CHUNK, b"hello\n")
    assert res.hash == hashlib.sha256(b"chunk\nhello\n").hexdigest()
    assert res.created and res.stored_bytes > 0
    assert store.get(res.hash, ObjectKind.CHUNK) == b"hello\n"
    assert store.exists(res.hash)


def test_empty_payload_is_a_valid_object(store):
    h = store.put(ObjectKind.SCHEMA, b"").hash
    assert store.get(h, ObjectKind.SCHEMA) == b""


def test_kind_is_part_of_the_name(store):
    a = store.put(ObjectKind.CHUNK, b"same").hash
    b = store.put(ObjectKind.MANIFEST, b"same").hash
    assert a != b


def test_identical_content_is_stored_once(store):
    first = store.put(ObjectKind.CHUNK, b"x" * 1000)
    files = all_files(store)
    second = store.put(ObjectKind.CHUNK, b"x" * 1000)
    assert second.hash == first.hash
    assert not second.created and second.stored_bytes == 0
    assert all_files(store) == files


def test_layout_two_char_folder_and_compressed(store):
    payload = b"abc" * 10_000
    res = store.put(ObjectKind.CHUNK, payload)
    path = store.objects / res.hash[:2] / res.hash[2:]
    assert path.is_file()
    raw = path.read_bytes()
    assert zlib.decompress(raw) == b"chunk\n" + payload
    assert len(raw) < len(payload) // 10


def test_missing_object(store):
    with pytest.raises(ObjectNotFoundError):
        store.get(object_hash(ObjectKind.CHUNK, b"never stored"), ObjectKind.CHUNK)
    assert not store.exists(object_hash(ObjectKind.CHUNK, b"never stored"))


def test_wrong_kind_is_refused(store):
    h = store.put(ObjectKind.CHUNK, b"data").hash
    with pytest.raises(ObjectCorruptError, match="expected 'manifest'"):
        store.get(h, ObjectKind.MANIFEST)


def test_flipped_byte_is_detected(store):
    h = store.put(ObjectKind.CHUNK, b"some row data\n" * 100).hash
    path = store.path_for(h)
    raw = bytearray(path.read_bytes())
    raw[len(raw) // 2] ^= 0x01
    path.write_bytes(bytes(raw))
    with pytest.raises(ObjectCorruptError):
        store.get(h, ObjectKind.CHUNK)


def test_forged_but_well_formed_object_is_detected(store):
    """Valid zlib, valid kind, different content: only the hash check catches it."""
    h = store.put(ObjectKind.CHUNK, b"1\tAlice\n").hash
    store.path_for(h).write_bytes(zlib.compress(b"chunk\n1\tMallory\n", 1))
    with pytest.raises(ObjectCorruptError, match="does not match its name"):
        store.get(h, ObjectKind.CHUNK)


def test_put_repairs_a_damaged_existing_object(store):
    h = store.put(ObjectKind.CHUNK, b"good").hash
    store.path_for(h).write_bytes(zlib.compress(b"chunk\nbad", 1))
    res = store.put(ObjectKind.CHUNK, b"good")
    assert res.created, "a damaged copy must be rewritten, not trusted"
    assert store.get(h, ObjectKind.CHUNK) == b"good"


@pytest.mark.parametrize("bad", ["", "abc", "../" + "a" * 61, "A" * 64, "g" * 64, "a" * 65])
def test_malformed_names_never_reach_the_filesystem(store, bad):
    with pytest.raises(ValueError):
        store.get(bad, ObjectKind.CHUNK)
    with pytest.raises(ValueError):
        store.exists(bad)


@pytest.mark.parametrize("failing", ["fsync", "replace"])
def test_failed_write_leaves_no_object_and_no_temp_file(store, monkeypatch, failing):
    def boom(*a, **k):
        raise OSError("simulated disk failure")
    monkeypatch.setattr(local_mod.os, failing, boom)
    with pytest.raises(OSError, match="simulated"):
        store.put(ObjectKind.CHUNK, b"payload")
    monkeypatch.undo()
    assert store.temp_files() == []
    assert not store.exists(object_hash(ObjectKind.CHUNK, b"payload"))
    # and a retry simply works
    assert store.put(ObjectKind.CHUNK, b"payload").created


def test_temp_files_are_never_mistaken_for_objects(store):
    h = store.put(ObjectKind.CHUNK, b"x").hash
    (store.objects / h[:2] / ".tmp-leftover").write_bytes(b"half written")
    assert store.get(h, ObjectKind.CHUNK) == b"x"
    assert len(store.temp_files()) == 1


def test_reopening_the_store_sees_existing_objects(store):
    h = store.put(ObjectKind.COMMIT, b"c").hash
    again = LocalObjectStore(store.root)
    assert again.get(h, ObjectKind.COMMIT) == b"c"
    assert os.path.isdir(again.objects)
