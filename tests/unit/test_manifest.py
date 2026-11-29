"""Manifest and commit objects: canonical bytes, strict decoding, validation."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from pgv.core.canonical import canonical_json
from pgv.core.manifest import (
    ChunkRef, Commit, Manifest, SequenceState, TableEntry, decode_commit, decode_manifest,
    encode_commit, encode_manifest,
)
from pgv.errors import ManifestFormatError

H = lambda s: hashlib.sha256(s.encode()).hexdigest()   # noqa: E731
EMPTY_DIGEST = hashlib.sha256(b"").hexdigest()


def table(**kw) -> TableEntry:
    base = dict(pk="id", columns=("id", "name"), width=100, rows=5, digest=H("d"),
                chunks=(ChunkRef(-1, H("a"), 2), ChunkRef(0, H("b"), 3)))
    base.update(kw)
    return TableEntry(**base)


def manifest() -> Manifest:
    return Manifest(H("schema"),
                    {"public.staff": table(),
                     "public.empty": TableEntry("id", ("id",), None, 0, EMPTY_DIGEST, ())},
                    {"public.staff_id_seq": SequenceState(7, True), "public.unused": SequenceState(1, False)})


def commit(**kw) -> Commit:
    base = dict(parents=(H("p"),), manifest=H("m"), message="Add staff é", author="dev",
                time=datetime(2026, 11, 28, 12, 0, 0, 123456, tzinfo=timezone.utc), pg_major=16)
    base.update(kw)
    return Commit(**base)


def test_manifest_round_trip():
    m = manifest()
    assert decode_manifest(encode_manifest(m)) == m


def test_manifest_bytes_do_not_depend_on_dict_order():
    m = manifest()
    reordered = Manifest(m.schema, dict(reversed(list(m.tables.items()))),
                         dict(reversed(list(m.sequences.items()))))
    assert encode_manifest(m) == encode_manifest(reordered)


def test_manifest_text_is_compact_sorted_ascii():
    blob = encode_manifest(manifest())
    assert b" " not in blob
    blob.decode("ascii")
    assert list(json.loads(blob)) == ["format", "schema", "sequences", "tables"]


def test_referenced_objects():
    m = manifest()
    assert m.referenced_objects() == {H("schema"), H("a"), H("b")}


def test_commit_round_trip_and_utc_normalisation():
    c = commit()
    assert decode_commit(encode_commit(c)) == c
    local = commit(time=c.time.astimezone(timezone(timedelta(hours=5, minutes=30))))
    assert encode_commit(local) == encode_commit(c)        # same instant, same bytes, same commit id


def test_commit_records_pg_major_and_parents():
    d = json.loads(encode_commit(commit(parents=(H("a"), H("b")))))
    assert d["pg_major"] == 16 and d["parents"] == [H("a"), H("b")]
    assert d["time"] == "2026-11-28T12:00:00.123456Z"


def test_root_commit_has_no_parents():
    assert decode_commit(encode_commit(commit(parents=()))).parents == ()


@pytest.mark.parametrize("kw, msg", [
    (dict(rows=4), "add up to 5"),
    (dict(chunks=(ChunkRef(0, H("a"), 2), ChunkRef(0, H("b"), 3))), "strictly increasing"),
    (dict(chunks=(ChunkRef(1, H("a"), 2), ChunkRef(0, H("b"), 3))), "strictly increasing"),
    (dict(chunks=(ChunkRef(0, H("a"), 0), ChunkRef(1, H("b"), 5))), "chunk rows must be >= 1"),
    (dict(chunks=(ChunkRef(0, "nothex", 5),)), "chunk hash"),
    (dict(width=None), "must have a key-range width"),
    (dict(width=0), "width must be >= 1"),
    (dict(pk="nope"), "not made of the columns"),
    (dict(columns=("id", "id")), "unique"),
    (dict(digest="x"), "table digest"),
])
def test_table_entry_validation(kw, msg):
    with pytest.raises(ManifestFormatError, match=msg):
        table(**kw)


@pytest.mark.parametrize("kw, msg", [
    (dict(parents=(H("a"), H("a"))), "same parent twice"),
    (dict(parents=(H("a"), H("b"), H("c"))), "at most two"),
    (dict(parents=("short",)), "parent commit"),
    (dict(time=datetime(2026, 1, 1)), "time zone"),
    (dict(pg_major=9), ">= 10"),
    (dict(pg_major=True), "integer"),
])
def test_commit_validation(kw, msg):
    with pytest.raises(ManifestFormatError, match=msg):
        commit(**kw)


def _tamper(blob: bytes, fn) -> bytes:
    d = json.loads(blob)
    fn(d)
    return canonical_json(d)


@pytest.mark.parametrize("fn, msg", [
    (lambda d: d.update(format="pgv-manifest/9"), "unsupported manifest format"),
    (lambda d: d.update(extra=1), "unexpected fields"),
    (lambda d: d.pop("sequences"), "missing fields"),
    (lambda d: d["tables"]["public.staff"].update(rows="5"), "integer"),
    (lambda d: d["tables"]["public.staff"]["chunks"].append([5, "x"]), "bucket, hash, rows"),
    (lambda d: d["sequences"].update({"public.s": [1, "yes"]}), "true/false"),
    (lambda d: d["tables"]["public.staff"].pop("digest"), "missing fields"),
])
def test_manifest_decoder_is_strict(fn, msg):
    with pytest.raises(ManifestFormatError, match=msg):
        decode_manifest(_tamper(encode_manifest(manifest()), fn))


@pytest.mark.parametrize("blob, msg", [
    (b'{"a":1,"a":2}', "duplicate"),
    (b'{"a":1.5}', "non-integer"),
    (b'{"a":NaN}', "non-integer"),
    (b"[1]", "must be a JSON object"),
    (b"{not json", "not valid JSON"),
    (b'{"format": "pgv-manifest/1"}', "canonical"),       # a space: not canonical
    ('{"a":"é"}'.encode(), "not valid JSON"),         # raw non-ASCII byte
])
def test_non_canonical_or_invalid_json_is_refused(blob, msg):
    with pytest.raises(ManifestFormatError, match=msg):
        decode_manifest(blob)


def test_canonical_json_refuses_floats():
    with pytest.raises(ManifestFormatError, match="floating-point"):
        canonical_json({"x": [1, 2.0]})


def test_commit_decoder_is_strict():
    blob = encode_commit(commit())
    with pytest.raises(ManifestFormatError, match="not in"):
        decode_commit(_tamper(blob, lambda d: d.update(time="2026-11-28 12:00:00")))
    with pytest.raises(ManifestFormatError, match="unsupported commit format"):
        decode_commit(_tamper(blob, lambda d: d.update(format="x")))


def test_any_content_change_changes_the_bytes():
    m = manifest()
    other = replace(m, sequences={**m.sequences, "public.staff_id_seq": SequenceState(8, True)})
    assert encode_manifest(m) != encode_manifest(other)
