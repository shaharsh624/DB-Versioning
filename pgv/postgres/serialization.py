"""Exact, repeatable capture of table rows.

Design (experiment E1):
  * Every value is read as the text PostgreSQL itself prints (COPY text
    format) under pinned session settings.  Text is lossless for every type
    we support: numeric keeps its scale (1.0 != 1.00), floats print the
    shortest exact form, bytea is hex, and so on.
  * A value is either NULL or a string.  NULL and the empty string are
    different, and so is a real backslash-N versus NULL.
  * A row is encoded with length prefixes so no two different rows can
    produce the same bytes.
  * Rows are ordered by their encoded bytes, never by PostgreSQL's ORDER BY,
    because PostgreSQL's order depends on the database's collation.
"""
from __future__ import annotations

import hashlib
from collections.abc import Iterable, Iterator, Sequence

import psycopg
from psycopg import sql

from pgv.errors import UnsupportedTypeError
from pgv.postgres.catalog import ColumnInfo, table_columns
from pgv.postgres.connection import ensure_pinned

Row = tuple[str | None, ...]

# Base types whose text form we have verified round-trips exactly.
SUPPORTED_BASE_TYPES = frozenset({
    "int2", "int4", "int8", "numeric", "float4", "float8", "bool",
    "text", "varchar", "bpchar", "uuid", "bytea", "json", "jsonb",
    "date", "time", "timetz", "timestamp", "timestamptz", "interval",
    # Phase 4c (decision 48), each checked by an exact round-trip test:
    "inet", "cidr", "macaddr", "macaddr8", "bit", "varbit", "xml", "money",
    # Pagila trial T7 (decision 70): full-text search values print in one canonical form
    # (lexemes sorted and merged, positions and weights listed), independent of any setting.
    "tsvector", "tsquery",
})

# PostgreSQL's built-in range and multirange types: their text form is built from the
# element type's text form, and every element type here is supported above.
SUPPORTED_RANGE_TYPES = frozenset({
    "int4range", "int8range", "numrange", "daterange", "tsrange", "tstzrange",
    "int4multirange", "int8multirange", "nummultirange", "datemultirange", "tsmultirange",
    "tstzmultirange",
})

# Phase 6b (decision 71): types that an EXTENSION creates, as (extension, type).  Only these, each proven
# by an exact round-trip test (tests/integration/test_extensions.py); any other extension type is refused by
# name.  Their text forms: pgvector prints the shortest exact form of each float (like float4/float8 with
# extra_float_digits >= 1); citext is text; hstore, ltree and cube print one canonical form.
SUPPORTED_EXTENSION_TYPES = frozenset({
    ("vector", "vector"), ("vector", "halfvec"), ("vector", "sparsevec"),
    ("citext", "citext"), ("hstore", "hstore"), ("ltree", "ltree"), ("cube", "cube"),
})

_KIND_NAMES = {"d": "domain", "c": "composite", "r": "range", "m": "multirange",
               "p": "pseudo-type"}


def _scalar_ok(type_name: str | None, kind: str | None, extension: str | None = None) -> bool:
    # domains ("d") are validated with the schema (their base type must be supported)
    # composite ("c") and range ("r", "m") types of the schema are validated with the schema (decision 56)
    if extension is not None:                  # a type made by an extension: only the tested ones
        return kind == "b" and (extension, type_name) in SUPPORTED_EXTENSION_TYPES
    return kind in ("e", "d", "c") or (kind == "b" and type_name in SUPPORTED_BASE_TYPES) \
        or kind in ("r", "m")


def check_supported(schema: str, table: str, columns: Sequence[ColumnInfo]) -> None:
    """Raise UnsupportedTypeError listing every column we cannot handle."""
    problems: list[str] = []
    for col in columns:
        if col.is_generated:
            problems.append(f"{col.name} (generated column)")
            continue
        name, kind = (col.elem_type_name, col.elem_type_kind) if col.is_array \
            else (col.type_name, col.type_kind)
        if not _scalar_ok(name, kind, col.type_extension):
            what = _KIND_NAMES.get(kind or "", "type")
            problems.append(f"{col.name} ({col.type_sql}, {what})")
    if problems:
        raise UnsupportedTypeError(
            f"{schema}.{table} has columns pgv cannot save exactly yet: "
            + ", ".join(problems))


def capture_rows(conn: psycopg.Connection, schema: str, table: str,
                 columns: Sequence[ColumnInfo] | None = None) -> Iterator[Row]:
    """Yield every row as a tuple of (str | None), in unspecified order."""
    ensure_pinned(conn)
    cols = list(columns) if columns is not None else table_columns(conn, schema, table)
    check_supported(schema, table, cols)
    query = sql.SQL("COPY (SELECT {cols} FROM {tbl}) TO STDOUT").format(
        cols=sql.SQL(", ").join(sql.Identifier(c.name) for c in cols),
        tbl=sql.Identifier(schema, table))
    with conn.cursor() as cur, cur.copy(query) as copy:
        for row in copy.rows():
            yield tuple(row)


def load_rows(conn: psycopg.Connection, schema: str, table: str,
              columns: Sequence[ColumnInfo], rows: Iterable[Row]) -> int:
    """Insert captured rows with COPY.  Returns the number of rows loaded."""
    ensure_pinned(conn)
    query = sql.SQL("COPY {tbl} ({cols}) FROM STDIN").format(
        tbl=sql.Identifier(schema, table),
        cols=sql.SQL(", ").join(sql.Identifier(c.name) for c in columns))
    count = 0
    with conn.cursor() as cur, cur.copy(query) as copy:
        for row in rows:
            copy.write_row(row)
            count += 1
    return count


def encode_row(row: Row) -> bytes:
    """Unambiguous bytes for one row (column count, then each cell)."""
    parts = [len(row).to_bytes(4, "big")]
    for cell in row:
        if cell is None:
            parts.append(b"\x00")
        else:
            data = cell.encode("utf-8")
            parts.append(b"\x01" + len(data).to_bytes(8, "big") + data)
    return b"".join(parts)


def table_digest(rows: Iterable[Row]) -> str:
    """SHA-256 of a table's content, independent of row order."""
    encoded = sorted(encode_row(r) for r in rows)
    h = hashlib.sha256()
    h.update(len(encoded).to_bytes(8, "big"))
    for e in encoded:
        h.update(e)
    return h.hexdigest()
