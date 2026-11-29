"""How a table's rows are keyed and grouped into chunks (decisions 13, 44, 45).

Three kinds of primary key, chosen from the key's columns and types:

  int    ONE smallint/integer/bigint column.  Fixed-width key RANGES (Phase 1):
         bucket = key // width.  Keys in chunks are Python ints.  A record UUID is
         invented per row and carried from the parent.  Merge can renumber.
  uuid   ONE uuid column.  The key IS the record identity (no invented UUID).
         bucket = the first `bits` bits of the UUID, so time-ordered UUIDs (v7) put
         new rows in the last buckets.  Keys in chunks are the UUID's text (bytes).
  hash   anything else (text, numeric, dates, composite keys...).  A record UUID per
         row, carried from the parent.  bucket = the first `bits` bits of the MD5 of
         the key's canonical text.  MD5 is used only to spread keys evenly (not for
         security) and gives the same answer on every PostgreSQL version.

Canonical key text = the key columns exactly as COPY prints them (already escaped),
joined by a tab: the same bytes that are in the row's line.  Keys are compared and
sorted by these BYTES, never by the database's collation (which can differ between
servers).

PostgreSQL must produce the same bucket while streaming (so rows arrive grouped by
bucket and memory still holds one bucket).  It therefore re-creates COPY's escaping
in SQL (`key_text_sql`); the snapshotter checks every row's bucket in Python too and
stops if the two ever disagree, instead of filing a row in the wrong chunk.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from uuid import UUID

from psycopg import sql

from pgv.core.chunks import MIN_CHUNK_BYTES, TARGET_CHUNKS_PER_TABLE
from pgv.errors import DataIntegrityError

INT_TYPES = frozenset({"int2", "int4", "int8"})
MAX_BITS = 24                      # at most 16.7 million buckets


def kind_for(type_names: tuple[str, ...]) -> str:
    """The key kind for a primary key with these column types (pg_type names)."""
    if len(type_names) == 1 and type_names[0] in INT_TYPES:
        return "int"
    if len(type_names) == 1 and type_names[0] == "uuid":
        return "uuid"
    return "hash"


def choose_bits(rows: int, total_bytes: int) -> int:
    """Bucket count 2**bits aiming at chunks of max(16 KB, table size / 8192), like decision 10."""
    target = max(MIN_CHUNK_BYTES, total_bytes // TARGET_CHUNKS_PER_TABLE)
    buckets = max(1, math.ceil(total_bytes / target))
    return min(MAX_BITS, max(0, math.ceil(math.log2(buckets))))


def _top_bits(value32: int, bits: int) -> int:
    return value32 >> (32 - bits) if bits else 0


@dataclass(frozen=True)
class KeySpec:
    kind: str                      # int | uuid | hash
    columns: tuple[str, ...]       # primary-key columns, in key order
    param: int                     # int: range width; uuid/hash: bits

    # -- Python side ---------------------------------------------------------------
    def key_of(self, fields: list[bytes | None], indexes: tuple[int, ...]) -> int | bytes:
        """The key of a row, from its raw (still escaped) COPY fields."""
        parts = [fields[i] for i in indexes]
        if any(p is None for p in parts):
            raise DataIntegrityError("a primary-key column is NULL")
        if self.kind == "int":
            return int(parts[0])                              # type: ignore[arg-type]
        return b"\t".join(parts)                              # type: ignore[arg-type]

    def bucket(self, key: int | bytes) -> int:
        if self.kind == "int":
            return key // self.param                          # type: ignore[operator]
        if self.kind == "uuid":
            return _top_bits(int(key[:8], 16), self.param)    # type: ignore[index]
        return _top_bits(int(hashlib.md5(key).hexdigest()[:8], 16), self.param)   # type: ignore[arg-type]

    def in_bucket(self, key: int | bytes, bucket: int) -> bool:
        return self.bucket(key) == bucket

    def record_uuid(self, key: int | bytes) -> UUID | None:
        """For uuid keys the key IS the identity; None for the other kinds."""
        return UUID(key.decode("ascii")) if self.kind == "uuid" else None   # type: ignore[union-attr]

    def display(self, key: int | bytes) -> str:
        return str(key) if self.kind == "int" else key.decode("utf-8", "replace").replace("\t", ", ")  # type: ignore[union-attr]

    # -- SQL side (streaming in bucket order) ---------------------------------------------
    def key_text_sql(self) -> sql.Composable:
        """The canonical key text, computed by PostgreSQL: each column's text with COPY's
        escaping (backslash first, then the control characters COPY escapes), joined by tabs."""
        def esc(col: str) -> sql.Composable:
            expr: sql.Composable = sql.SQL("{}::text").format(sql.Identifier(col))
            for char, code in (("\\", None), ("b", 8), ("f", 12), ("n", 10), ("r", 13), ("t", 9), ("v", 11)):
                if code is None:
                    expr = sql.SQL("replace({}, '\\', '\\\\')").format(expr)
                else:
                    expr = sql.SQL("replace({}, chr({}), '\\{}')").format(expr, sql.Literal(code), sql.SQL(char))
            return expr
        if len(self.columns) == 1:
            return esc(self.columns[0])
        return sql.SQL("concat_ws(chr(9), {})").format(sql.SQL(", ").join(esc(c) for c in self.columns))

    def bucket_sql(self) -> sql.Composable:
        bits = sql.Literal(32 - self.param)
        if self.kind == "uuid":
            first8 = sql.SQL("substr({}::text, 1, 8)").format(sql.Identifier(self.columns[0]))
        else:
            first8 = sql.SQL("substr(md5({}), 1, 8)").format(self.key_text_sql())
        if self.param == 0:
            return sql.SQL("0")
        return sql.SQL("(('x' || lpad({}, 16, '0'))::bit(64)::bigint >> {})").format(first8, bits)

    def copy_query(self, table: sql.Composable, columns: tuple[str, ...]) -> sql.Composed:
        """COPY ... TO STDOUT that yields rows in CHUNK order.  For uuid/hash keys each
        line starts with an extra field, the bucket PostgreSQL computed; strip it with
        `split_line`.  Integer keys need no extra field (bucket = key // width)."""
        cols = sql.SQL(", ").join(sql.Identifier(c) for c in columns)
        if self.kind == "int":
            return sql.SQL("COPY (SELECT {} FROM {} ORDER BY {}) TO STDOUT").format(
                cols, table, sql.Identifier(self.columns[0]))
        return sql.SQL("COPY (SELECT {}, {} FROM {} ORDER BY 1, convert_to({}, 'UTF8')) TO STDOUT").format(
            self.bucket_sql(), cols, table, self.key_text_sql())

    def split_line(self, line: bytes) -> tuple[int | None, bytes]:
        if self.kind == "int":
            return None, line
        bucket, rest = line.split(b"\t", 1)
        return int(bucket), rest
