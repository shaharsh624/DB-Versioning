"""Chunk binary format, key-range bucketing and width choice."""
from __future__ import annotations

import struct
import uuid

import pytest

from pgv.core.chunks import (
    MAGIC, Chunk, LineDigest, bucket_of, bucket_range, choose_width, decode_chunk, encode_chunk, make_chunk,
)
from pgv.errors import ChunkFormatError


def ids(n: int) -> list[uuid.UUID]:
    return [uuid.UUID(int=i + 1) for i in range(n)]


def sample(n: int = 3) -> Chunk:
    keys = [-5, 0, 7, 9, 12][:n]
    return make_chunk(ids(n), keys, [f"{k}\tname {k}\n".encode() for k in keys])


def test_round_trip():
    c = sample()
    blob = encode_chunk(c)
    assert blob.startswith(MAGIC)
    assert decode_chunk(blob) == c


def test_layout_is_exactly_as_specified():
    c = sample(2)
    blob = encode_chunk(c)
    assert blob[:4] == b"PGC1"
    assert struct.unpack(">I", blob[4:8]) == (2,)
    assert blob[8:24] == c.uuids[0].bytes and blob[24:40] == c.uuids[1].bytes
    assert struct.unpack(">2q", blob[40:56]) == (-5, 0)
    assert blob[56:] == b"-5\tname -5\n0\tname 0\n"


def test_encoding_is_deterministic():
    assert encode_chunk(sample()) == encode_chunk(sample())


def test_lines_split_only_on_newline():
    # \r and other line-break-like bytes are data, not row ends
    c = make_chunk(ids(2), [1, 2], [b"1\ta\rb\x0bc\x1cd\n", b"2\tx\n"])
    assert c.lines() == [b"1\ta\rb\x0bc\x1cd\n", b"2\tx\n"]


@pytest.mark.parametrize("uuids, keys, data, msg", [
    ([], [], b"", "at least one row"),
    (ids(1), [1, 2], b"1\n2\n", "record UUIDs for 2 keys"),
    (ids(2), [2, 1], b"2\n1\n", "not strictly increasing"),
    (ids(2), [1, 1], b"1\n1\n", "not strictly increasing"),
    ([uuid.UUID(int=1)] * 2, [1, 2], b"1\n2\n", "appears twice"),
    (ids(1), [2 ** 63], b"x\n", "64 bits"),
    (ids(1), [True], b"x\n", "not an integer"),
    (ids(1), ["1"], b"x\n", "not an integer"),
    (["not-a-uuid"], [1], b"x\n", "not a UUID"),
    (ids(2), [1, 2], b"1\n", "found 1 newlines"),
    (ids(1), [1], b"1\n2\n", "found 2 newlines"),
    (ids(1), [1], b"1", "found 0 newlines"),
    (ids(2), [1, 2], b"1\n\n2", "newline-terminated"),
])
def test_encoder_refuses_malformed_chunks(uuids, keys, data, msg):
    with pytest.raises(ChunkFormatError, match=msg):
        Chunk(tuple(uuids), tuple(keys), data)


def test_decoder_refuses_bad_magic():
    blob = bytearray(encode_chunk(sample()))
    blob[:4] = b"PGC9"
    with pytest.raises(ChunkFormatError, match="magic"):
        decode_chunk(bytes(blob))


@pytest.mark.parametrize("cut", [0, 3, 7, 8, 20, 50])
def test_decoder_refuses_truncation(cut):
    blob = encode_chunk(sample())
    with pytest.raises(ChunkFormatError):
        decode_chunk(blob[:cut])


def test_decoder_refuses_lost_last_line():
    blob = encode_chunk(sample())
    with pytest.raises(ChunkFormatError, match="newlines"):
        decode_chunk(blob[:-3])


def test_decoder_refuses_keys_out_of_order():
    c = sample(2)
    blob = bytearray(encode_chunk(c))
    blob[40:56] = struct.pack(">2q", 9, 3)
    with pytest.raises(ChunkFormatError, match="strictly increasing"):
        decode_chunk(bytes(blob))


def test_decoder_refuses_row_count_mismatch():
    blob = bytearray(encode_chunk(sample(3)))
    blob[4:8] = struct.pack(">I", 2)      # header lies: says 2 rows, 3 lines follow
    with pytest.raises(ChunkFormatError):
        decode_chunk(bytes(blob))


# -- buckets -------------------------------------------------------------------

@pytest.mark.parametrize("key, width, bucket", [
    (0, 10, 0), (9, 10, 0), (10, 10, 1), (-1, 10, -1), (-10, 10, -1), (-11, 10, -2), (5, 1, 5),
])
def test_bucket_of_uses_floor_division(key, width, bucket):
    assert bucket_of(key, width) == bucket
    lo, hi = bucket_range(bucket, width)
    assert lo <= key <= hi and hi - lo + 1 == width


def test_width_targets_16kb_for_small_tables():
    # 1,000 rows of 100 bytes, keys 1..1000: 16 KB / 100 B = 163 rows per chunk
    assert choose_width(1000, 100_000, 1, 1000) == 163


def test_width_targets_table_size_over_8192_for_large_tables():
    # 10M rows x 100 B = 1 GB -> target 122 KB per chunk -> ~1220 rows per chunk
    w = choose_width(10_000_000, 1_000_000_000, 1, 10_000_000)
    chunks = 10_000_000 / w
    assert abs(chunks - 8192) / 8192 < 0.01      # "about" 8192: integer rounding adds a few


def test_width_widens_for_sparse_keys():
    dense = choose_width(1000, 100_000, 1, 1000)
    sparse = choose_width(1000, 100_000, 1, 3000)       # only every 3rd key used
    assert sparse == 3 * dense


def test_width_is_at_least_one():
    assert choose_width(10, 10 * 1_000_000, 1, 10) == 1   # huge rows


@pytest.mark.parametrize("args", [(0, 0, 1, 1), (5, 4, 1, 5), (5, 50, 9, 1)])
def test_width_refuses_nonsense(args):
    with pytest.raises(ValueError):
        choose_width(*args)


def test_line_digest_depends_on_order_and_content():
    def digest(*datas: bytes) -> str:
        d = LineDigest()
        for x in datas:
            d.update(x, x.count(b"\n"))
        return d.hexdigest()
    assert digest(b"1\ta\n", b"2\tb\n") == digest(b"1\ta\n2\tb\n")     # chunking does not matter
    assert digest(b"1\ta\n2\tb\n") != digest(b"2\tb\n1\ta\n")
    assert digest(b"1\ta\n") != digest(b"1\tb\n")
