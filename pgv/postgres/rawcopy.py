"""Rows as PostgreSQL's own COPY text lines, kept byte-for-byte.

Idea (experiment E7): PostgreSQL already prints each row as ONE line and can
read the same line back with COPY.  If we store those lines unchanged we skip
parsing and re-formatting every value in Python.  The line is an exact,
unambiguous encoding of the row (tab separates fields, backslash escapes tab,
newline and backslash, \\N is NULL), so equal lines <=> equal rows, provided the
session is pinned (see connection.py).

The wire protocol guarantees that each message from the server holds exactly
one row, so iterating over a COPY stream yields one line per row.
"""
from __future__ import annotations

from collections.abc import Iterator, Sequence

import psycopg
from psycopg import sql

from pgv.postgres.catalog import ColumnInfo
from pgv.postgres.connection import ensure_pinned
from pgv.postgres.serialization import check_supported

_SIMPLE = {ord("b"): "\b", ord("f"): "\f", ord("n"): "\n", ord("r"): "\r", ord("t"): "\t", ord("v"): "\v"}


def capture_lines(conn: psycopg.Connection, schema: str, table: str,
                  columns: Sequence[ColumnInfo]) -> Iterator[bytes]:
    """Yield one raw COPY text line (including the trailing newline) per row."""
    ensure_pinned(conn)
    check_supported(schema, table, columns)
    query = sql.SQL("COPY (SELECT {cols} FROM {tbl}) TO STDOUT").format(
        cols=sql.SQL(", ").join(sql.Identifier(c.name) for c in columns),
        tbl=sql.Identifier(schema, table))
    with conn.cursor() as cur, cur.copy(query) as copy:
        for message in copy:
            yield bytes(message)


def load_data(conn: psycopg.Connection, schema: str, table: str,
              columns: Sequence[ColumnInfo], chunks: Iterator[bytes] | Sequence[bytes]) -> None:
    """Feed raw lines straight back into COPY FROM; no per-row Python work."""
    ensure_pinned(conn)
    query = sql.SQL("COPY {tbl} ({cols}) FROM STDIN").format(
        tbl=sql.Identifier(schema, table),
        cols=sql.SQL(", ").join(sql.Identifier(c.name) for c in columns))
    with conn.cursor() as cur, cur.copy(query) as copy:
        for data in chunks:
            copy.write(data)


def split_fields(line: bytes) -> list[bytes | None]:
    """Fields of one line; None for SQL NULL.  Values stay escaped."""
    if line.endswith(b"\n"):
        line = line[:-1]
    return [None if f == b"\\N" else f for f in line.split(b"\t")]


def unescape(field: bytes) -> str:
    """Decode one escaped COPY text field into the real string."""
    if b"\\" not in field:
        return field.decode("utf-8")
    out = bytearray()
    i, n = 0, len(field)
    while i < n:
        c = field[i]
        if c != 0x5C or i + 1 >= n:      # not a backslash (or a lone trailing one)
            out.append(c); i += 1; continue
        d = field[i + 1]
        if d in _SIMPLE:
            out += _SIMPLE[d].encode(); i += 2
        elif 0x30 <= d <= 0x37:          # octal, up to 3 digits
            j = i + 1
            while j < n and j < i + 4 and 0x30 <= field[j] <= 0x37:
                j += 1
            out.append(int(field[i + 1:j], 8) & 0xFF); i = j
        elif d == 0x78 and i + 2 < n and chr(field[i + 2]) in "0123456789abcdefABCDEF":   # \xH or \xHH
            j = i + 2
            while j < n and j < i + 4 and chr(field[j]) in "0123456789abcdefABCDEF":
                j += 1
            out.append(int(field[i + 2:j], 16)); i = j
        else:                            # \\ and any other escaped char stand for themselves
            out.append(d); i += 2
    return out.decode("utf-8")


def parse_line(line: bytes) -> tuple[str | None, ...]:
    return tuple(None if f is None else unescape(f) for f in split_fields(line))
