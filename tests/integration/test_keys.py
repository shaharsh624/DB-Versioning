"""Key kinds (Phase 4c): PostgreSQL and Python must agree on every key's text and bucket."""
from __future__ import annotations

import uuid

import pytest
from psycopg import sql

from pgv.core.chunks import Chunk, decode_chunk, encode_chunk
from pgv.core.keys import KeySpec, choose_bits, kind_for
from pgv.core.manifest import TableEntry, decode_manifest, encode_manifest, Manifest
from pgv.errors import ChunkFormatError
from pgv.postgres.connection import connect
from pgv.postgres.rawcopy import split_fields

NASTY = ["plain", "tab\there", "new\nline", "cr\rx", "back\\slash", "\\N", "bell\bform\fvert\vend",
         "emoji \U0001F600", "", " leading", "trailing ", "é", "a" * 300]


def rows_in_chunk_order(conn, spec: KeySpec, table: str, columns: tuple[str, ...]):
    """(bucket from PostgreSQL, key from Python, bucket from Python) for every row, in stream order."""
    out = []
    with conn.cursor() as cur, cur.copy(spec.copy_query(sql.Identifier("public", table), columns)) as cp:
        for message in cp:
            b_sql, line = spec.split_line(bytes(message))
            fields = split_fields(line)
            key = spec.key_of(fields, tuple(columns.index(c) for c in spec.columns))
            out.append((b_sql, key, spec.bucket(key)))
    return out


@pytest.mark.parametrize("bits", [0, 3, 8])
def test_text_keys_with_every_escaped_character_agree(create_database, bits):
    with connect(create_database()) as c:
        c.execute("CREATE TABLE t (k text PRIMARY KEY, v int)")
        with c.cursor() as cur:
            cur.executemany("INSERT INTO t VALUES (%s, 1)", [(x,) for x in NASTY])
        c.commit()
        spec = KeySpec("hash", ("k",), bits)
        rows = rows_in_chunk_order(c, spec, "t", ("k", "v"))
    assert len(rows) == len(NASTY)
    assert all(b_sql == b_py for b_sql, _, b_py in rows)                   # same bucket on both sides
    order = [(b, k) for b, k, _ in rows]
    assert order == sorted(order) and len(set(order)) == len(order)        # bucket, then key BYTES


def test_composite_keys_agree_and_sort_by_bytes(create_database):
    with connect(create_database()) as c:
        c.execute("CREATE TABLE ab (a text, b int, d date, n numeric, PRIMARY KEY (a, b, d, n))")
        with c.cursor() as cur:
            cur.executemany("INSERT INTO ab VALUES (%s, %s, %s, %s)",
                            [(x, i, f"2024-01-{1 + i % 28:02d}", f"{i}.50") for i, x in enumerate(NASTY)])
        c.commit()
        spec = KeySpec("hash", ("a", "b", "d", "n"), 4)
        rows = rows_in_chunk_order(c, spec, "ab", ("a", "b", "d", "n"))
    assert all(b_sql == b_py for b_sql, _, b_py in rows)
    assert all(k.count(b"\t") >= 3 for _, k, _ in rows)                    # four escaped fields, tab-joined
    order = [(b, k) for b, k, _ in rows]
    assert order == sorted(order)


def test_uuid_keys_are_ranges_of_their_128_bit_value(create_database):
    ids = sorted(uuid.uuid4() for _ in range(200))
    with connect(create_database()) as c:
        c.execute("CREATE TABLE u (id uuid PRIMARY KEY)")
        with c.cursor() as cur:
            cur.executemany("INSERT INTO u VALUES (%s)", [(i,) for i in ids])
        c.commit()
        width = 2 ** 122                                   # 64 ranges over the whole uuid space
        spec = KeySpec("uuid", ("id",), width)
        rows = rows_in_chunk_order(c, spec, "u", ("id",))
    assert all(b_sql is None for b_sql, _, _ in rows)      # no SQL bucket column: key order IS chunk order
    assert all(b_py == uuid.UUID(k.decode()).int // width for _, k, b_py in rows)
    assert [spec.record_uuid(k) for _, k, _ in rows] == ids
    assert [b for _, _, b in rows] == sorted(b for _, _, b in rows)


def test_kind_and_bits():
    assert kind_for(("int4",)) == "int" and kind_for(("uuid",)) == "uuid"
    assert kind_for(("text",)) == "hash" and kind_for(("int4", "int4")) == "hash"
    assert choose_bits(10, 1000) == 0                                         # tiny table: one bucket
    assert 2 ** choose_bits(1_000_000, 100_000_000) * 16 * 1024 >= 100_000_000 // 1


def test_pgc2_round_trip_and_validation():
    keys = (b"", b"a", b"b\tc", b"zz")                        # '' is a legal text primary key
    c = Chunk(tuple(uuid.uuid4() for _ in keys), keys, b"\t0\na\t1\nb\\tc\t2\nzz\t3\n")
    blob = encode_chunk(c)
    assert blob[:4] == b"PGC2" and decode_chunk(blob) == c
    with pytest.raises(ChunkFormatError, match="strictly increasing"):
        Chunk(c.uuids, (b"b", b"a", b"c", b"d"), c.data)
    with pytest.raises(ChunkFormatError, match="mixes"):
        Chunk(c.uuids, (b"a", 2, b"c", b"d"), c.data)                         # type: ignore[arg-type]
    with pytest.raises(ChunkFormatError, match="truncated"):
        decode_chunk(blob[:30])


def test_manifest_stays_v1_for_integer_keys_and_uses_v2_otherwise():
    h = "0" * 64
    plain = Manifest(h, {"public.i": TableEntry("id", ("id", "v"), 10, 0, h, ())})
    assert b"pgv-manifest/1" in encode_manifest(plain) and b'"key"' not in encode_manifest(plain)
    mixed = Manifest(h, {"public.i": TableEntry("id", ("id", "v"), 10, 0, h, ()),
                         "public.c": TableEntry(("a", "b"), ("a", "b"), 3, 0, h, (), "hash")})
    blob = encode_manifest(mixed)
    assert b"pgv-manifest/2" in blob and decode_manifest(blob) == mixed
    assert decode_manifest(encode_manifest(plain)) == plain
