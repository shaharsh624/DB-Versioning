"""E7 correctness: raw COPY lines carry EXACTLY the same information as the
parsed rows of E1, and can be loaded back without any parsing."""
from __future__ import annotations

import hashlib

import pytest

from pgv.errors import SessionNotPinnedError
from pgv.postgres.catalog import table_columns
from pgv.postgres.connection import connect
from pgv.postgres.rawcopy import capture_lines, load_data, parse_line, split_fields, unescape
from pgv.postgres.serialization import capture_rows
from tests.integration.test_serialization_roundtrip import ROWS, SETUP_SQL, insert_rows


def lines_digest(lines) -> str:
    h = hashlib.sha256()
    for line in sorted(lines):
        h.update(line)
    return h.hexdigest()


@pytest.fixture
def source(create_database):
    conn = connect(create_database("e7_src"))
    conn.execute(SETUP_SQL)
    insert_rows(conn, ROWS)
    yield conn
    conn.close()


def test_one_message_is_exactly_one_row(source):
    cols = table_columns(source, "public", "matrix")
    lines = list(capture_lines(source, "public", "matrix", cols))
    assert len(lines) == len(ROWS)
    assert all(l.endswith(b"\n") and l.count(b"\n") == 1 for l in lines)   # newlines inside values are escaped


def test_raw_lines_decode_to_exactly_the_rows_e1_produced(source):
    """Same information, nothing lost, nothing added: every cell of every row, including
    newlines, backslashes, \\N text, NULLs, emoji, arrays, bytea, -0, NaN ..."""
    cols = table_columns(source, "public", "matrix")
    from_raw = sorted(parse_line(l) for l in capture_lines(source, "public", "matrix", cols))
    from_e1 = sorted(capture_rows(source, "public", "matrix", cols))
    assert from_raw == from_e1


def test_raw_lines_round_trip_through_copy_without_parsing(source):
    cols = table_columns(source, "public", "matrix")
    lines = list(capture_lines(source, "public", "matrix", cols))
    source.execute("CREATE TABLE matrix_copy (LIKE matrix)")
    load_data(source, "public", "matrix_copy", cols, [b"".join(lines)])
    select = ", ".join(f"{c.name}::text" if c.type_name == "json" else c.name for c in cols)
    for a, b in (("matrix", "matrix_copy"), ("matrix_copy", "matrix")):
        assert source.execute(f"SELECT count(*) FROM (SELECT {select} FROM {a} EXCEPT SELECT {select} FROM {b}) d"
                              ).fetchone()[0] == 0
    again = list(capture_lines(source, "public", "matrix_copy", cols))
    assert lines_digest(again) == lines_digest(lines)       # byte-identical after the round trip


def test_digest_of_raw_lines_ignores_insert_order(source, create_database):
    cols = table_columns(source, "public", "matrix")
    want = lines_digest(capture_lines(source, "public", "matrix", cols))
    with connect(create_database("e7_rev")) as other:
        other.execute(SETUP_SQL)
        insert_rows(other, list(reversed(ROWS)))
        assert lines_digest(capture_lines(other, "public", "matrix", cols)) == want


def test_capture_refuses_an_unpinned_session(source, create_database):
    import psycopg
    cols = table_columns(source, "public", "matrix")
    raw = psycopg.connect(create_database("e7_unpinned"))
    try:
        raw.execute("SET DateStyle = 'SQL, DMY'")
        with pytest.raises(SessionNotPinnedError):
            list(capture_lines(raw, "public", "matrix", cols))
    finally:
        raw.close()


@pytest.mark.parametrize("raw, text", [
    (rb"plain", "plain"), (rb"a\tb", "a\tb"), (rb"a\nb\rc", "a\nb\rc"), (rb"back\\slash", "back\\slash"),
    (rb"\\N", "\\N"), (rb"\101\x42\x4a", "ABJ"), (rb"\b\f\v", "\b\f\v"), (rb"caf\303\251", "café"),
])
def test_unescape_matches_the_documented_copy_rules(raw, text):
    assert unescape(raw) == text


def test_null_marker_is_recognised_only_for_the_exact_marker():
    assert split_fields(b"1\t\\N\t\\\\N\t\n") == [b"1", None, b"\\\\N", b""]
