"""Data chunks: one stored piece of one table.

A table with a single integer primary key is cut into fixed-width KEY RANGES
("buckets"): with width 1000, keys 0..999 are bucket 0, 1000..1999 bucket 1,
and so on (decision 13).  Appending rows only creates or changes the last
buckets; editing a row rewrites only its own bucket.

Binary layout of one chunk (all integers big-endian):

    "PGC1"                      4 bytes   magic + format version
    n                           uint32    number of rows (>= 1)
    n x record UUID             16 bytes each, row order
    n x primary key             int64 each, strictly increasing
    n x COPY text line          PostgreSQL's own text for the row, each ending in "\n"

Why each part exists:
  * The COPY lines are exactly what `COPY ... TO STDOUT` printed (decision 14),
    so restore can hand them straight back to `COPY ... FROM STDIN` with no
    decoding in Python.  COPY text escapes newlines inside values as "\\n", so
    a raw newline byte only ever ends a row: counting newlines counts rows.
  * The UUIDs are the rows' permanent logical identities (decision 3: the
    identity map lives inside the chunks, so a commit is self-contained).
  * The keys are a copy of the primary key, kept separately so finding a row's
    identity never needs to parse its line.

Everything is validated both when encoding and when decoding: a malformed chunk
is never written and never trusted when read.
"""
from __future__ import annotations

import hashlib
import struct
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from uuid import UUID

from pgv.errors import ChunkFormatError

MAGIC = b"PGC1"            # integer keys: int64 key block
MAGIC2 = b"PGC2"           # uuid / hash keys (Phase 4c): length-prefixed key bytes, sorted bytewise
_KEYLEN = struct.Struct(">H")
_HEADER = struct.Struct(">4sI")
INT64_MIN, INT64_MAX = -(2 ** 63), 2 ** 63 - 1
MIN_CHUNK_BYTES = 16 * 1024          # decision 10: never aim below 16 KB ...
TARGET_CHUNKS_PER_TABLE = 8192       # ... nor above ~8192 chunks per table


@dataclass(frozen=True)
class Chunk:
    uuids: tuple[UUID, ...]
    keys: tuple[int, ...] | tuple[bytes, ...]   # ints (PGC1) or canonical key bytes (PGC2)
    data: bytes                       # the n COPY lines, concatenated

    def __post_init__(self) -> None:
        _validate(self.uuids, self.keys, self.data)

    @property
    def rows(self) -> int:
        return len(self.keys)

    def lines(self) -> list[bytes]:
        """The individual COPY lines, each still ending in a newline."""
        # split on b"\n" only: bytes.splitlines() would also split on \r etc.
        return [p + b"\n" for p in self.data.split(b"\n")[:-1]]


def _validate(uuids: Sequence[UUID], keys: Sequence[int], data: bytes) -> None:
    n = len(keys)
    if n == 0:
        raise ChunkFormatError("a chunk must hold at least one row (empty buckets are simply not stored)")
    if n > 0xFFFFFFFF:
        raise ChunkFormatError(f"too many rows for one chunk: {n}")
    if len(uuids) != n:
        raise ChunkFormatError(f"{len(uuids)} record UUIDs for {n} keys")
    for u in uuids:
        if not isinstance(u, UUID):
            raise ChunkFormatError(f"record identity {u!r} is not a UUID")
    if len(set(uuids)) != n:
        raise ChunkFormatError("the same record UUID appears twice in one chunk")
    as_bytes = isinstance(keys[0], bytes)
    prev = None
    for k in keys:
        if as_bytes:
            if not isinstance(k, bytes):
                raise ChunkFormatError("a chunk mixes integer and text keys")
            if len(k) > 0xFFFF:          # (an EMPTY key is legal: a text primary key can be '')
                raise ChunkFormatError(f"a key of {len(k)} bytes cannot be stored (at most 65535 bytes)")
        else:
            if type(k) is not int:     # bool is an int subclass; refuse it too
                raise ChunkFormatError(f"primary key {k!r} is not an integer")
            if not INT64_MIN <= k <= INT64_MAX:
                raise ChunkFormatError(f"primary key {k} does not fit in 64 bits")
        if prev is not None and k <= prev:
            raise ChunkFormatError(f"primary keys not strictly increasing ({prev!r} then {k!r})")
        prev = k
    newlines = data.count(b"\n")
    if newlines != n or not data.endswith(b"\n"):
        raise ChunkFormatError(f"expected exactly {n} newline-terminated COPY lines, found {newlines} newlines")


def encode_chunk(chunk: Chunk) -> bytes:
    n = chunk.rows
    if isinstance(chunk.keys[0], bytes):
        keyblock = b"".join(_KEYLEN.pack(len(k)) + k for k in chunk.keys)      # type: ignore[arg-type]
        return b"".join((_HEADER.pack(MAGIC2, n), b"".join(u.bytes for u in chunk.uuids), keyblock, chunk.data))
    return b"".join((
        _HEADER.pack(MAGIC, n),
        b"".join(u.bytes for u in chunk.uuids),
        struct.pack(f">{n}q", *chunk.keys),
        chunk.data,
    ))


def make_chunk(uuids: Iterable[UUID], keys: Iterable[int], lines: Iterable[bytes]) -> Chunk:
    return Chunk(tuple(uuids), tuple(keys), b"".join(lines))


def decode_chunk(blob: bytes) -> Chunk:
    if len(blob) < _HEADER.size:
        raise ChunkFormatError("chunk is truncated (no header)")
    magic, n = _HEADER.unpack_from(blob, 0)
    if magic == MAGIC2:
        return _decode_pgc2(blob, n)
    if magic != MAGIC:
        raise ChunkFormatError(f"not a pgv chunk (magic {magic!r})")
    ids_end = _HEADER.size + 16 * n
    keys_end = ids_end + 8 * n
    if len(blob) < keys_end:
        raise ChunkFormatError(f"chunk is truncated: header says {n} rows")
    uuids = tuple(UUID(bytes=blob[i:i + 16]) for i in range(_HEADER.size, ids_end, 16))
    keys = struct.unpack_from(f">{n}q", blob, ids_end)
    return Chunk(uuids, keys, blob[keys_end:])


def _decode_pgc2(blob: bytes, n: int) -> Chunk:
    ids_end = _HEADER.size + 16 * n
    if len(blob) < ids_end:
        raise ChunkFormatError(f"chunk is truncated: header says {n} rows")
    uuids = tuple(UUID(bytes=blob[i:i + 16]) for i in range(_HEADER.size, ids_end, 16))
    keys, pos = [], ids_end
    for _ in range(n):
        if pos + 2 > len(blob):
            raise ChunkFormatError("chunk is truncated inside its key block")
        (length,) = _KEYLEN.unpack_from(blob, pos)
        pos += 2
        if pos + length > len(blob):
            raise ChunkFormatError("chunk is truncated inside its key block")
        keys.append(blob[pos:pos + length])
        pos += length
    return Chunk(uuids, tuple(keys), blob[pos:])


# -- key ranges ---------------------------------------------------------------

def bucket_of(key: int, width: int) -> int:
    """Bucket number of a key.  Floor division, so negative keys work:
    with width 10, key -1 is in bucket -1 (keys -10..-1), not bucket 0."""
    return key // width


def bucket_range(bucket: int, width: int) -> tuple[int, int]:
    """Smallest and largest key a bucket can hold (both inclusive)."""
    return bucket * width, bucket * width + width - 1


def choose_width(rows: int, total_bytes: int, min_key: int, max_key: int) -> int:
    """Key-range width for a table, chosen ONCE at its first non-empty commit.

    Aim for chunks of max(16 KB, table size / 8192) bytes (decision 10):
      rows_per_chunk = target_bytes / average_row_bytes
      width          = rows_per_chunk * (key span / rows)
    The second factor accounts for gaps: if only every 3rd key is used, a
    range must be 3x wider to hold the same number of rows.
    """
    if rows < 1 or total_bytes < rows or min_key > max_key:
        raise ValueError(f"cannot size chunks for rows={rows}, bytes={total_bytes}, keys {min_key}..{max_key}")
    target = max(MIN_CHUNK_BYTES, total_bytes // TARGET_CHUNKS_PER_TABLE)
    avg = max(1, total_bytes // rows)
    rows_per_chunk = max(1, target // avg)
    span = max_key - min_key + 1
    return max(1, rows_per_chunk * span // rows)


class LineDigest:
    """SHA-256 over a table's COPY lines in primary-key order.

    Lines contain no raw newline except their terminator, so concatenating them
    is unambiguous: two tables have the same digest only if they have the same
    rows.  Fed one chunk at a time, so memory stays bounded."""

    def __init__(self) -> None:
        self._h = hashlib.sha256()
        self.rows = 0

    def update(self, data: bytes, rows: int) -> None:
        self._h.update(data)
        self.rows += rows

    def hexdigest(self) -> str:
        return self._h.hexdigest()
