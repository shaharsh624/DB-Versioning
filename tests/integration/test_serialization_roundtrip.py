"""Experiment E1: can every supported value be saved and restored exactly?"""
from __future__ import annotations

import psycopg
import pytest

from pgv.errors import SessionNotPinnedError, UnsupportedTypeError
from pgv.postgres.catalog import table_columns
from pgv.postgres.connection import connect, pin_session
from pgv.postgres.serialization import capture_rows, load_rows, table_digest

SETUP_SQL = """
CREATE TYPE mood AS ENUM ('sad', 'ok', 'happy');
CREATE TABLE matrix (
  id int PRIMARY KEY,
  c_int2 smallint, c_int4 integer, c_int8 bigint,
  c_numeric numeric, c_numeric_ts numeric(10,2),
  c_float4 real, c_float8 double precision,
  c_bool boolean, c_text text, c_varchar varchar(10), c_char char(5),
  c_date date, c_time time, c_timetz timetz,
  c_timestamp timestamp, c_timestamptz timestamptz, c_interval interval,
  c_uuid uuid, c_bytea bytea, c_json json, c_jsonb jsonb,
  c_mood mood, c_int_arr integer[], c_text_arr text[], c_mood_arr mood[]
);
"""

# Each row is a dict of column -> SQL literal.  Raw strings: the backslashes
# are meant for PostgreSQL, not for Python.
ROWS: list[dict[str, str]] = [
    # 1: ordinary values
    dict(id="1", c_int2="12", c_int4="123456", c_int8="9000000000",
         c_numeric="1234.5678", c_numeric_ts="99.90", c_float4="1.5",
         c_float8="3.141592653589793", c_bool="true", c_text="'hello'",
         c_varchar="'abc'", c_char="'ab'", c_date="'2024-02-29'",
         c_time="'13:45:10.123456'", c_timetz="'12:00:00+05:30'",
         c_timestamp="'2024-03-10 01:02:03.123456'",
         c_timestamptz="'2024-03-10 01:02:03.123456+09'",
         c_interval="'1 year 2 mons 3 days 04:05:06'",
         c_uuid="'123e4567-e89b-12d3-a456-426614174000'",
         c_bytea=r"'\x00ff10'", c_json=r"""'{"b": 1,   "a": [1, 2]}'""",
         c_jsonb=r"""'{"b": 1,   "a": [1, 2]}'""", c_mood="'ok'",
         c_int_arr="'{1,NULL,3}'", c_text_arr=r"""'{"a,b","c\"d",NULL,""}'""",
         c_mood_arr="'{sad,happy}'"),
    # 2: everything NULL
    dict(id="2"),
    # 3: extremes, empty values, JSON null, array with custom lower bound
    dict(id="3", c_int2="-32768", c_int4="2147483647", c_int8="-9223372036854775808",
         c_numeric="123456789012345678901234567890.123456789000", c_numeric_ts="-0.01",
         c_float4="3.4028235e38", c_float8="-1.7976931348623157e308", c_bool="false",
         c_text="''", c_varchar="''", c_char="''", c_date="'0044-03-15 BC'",
         c_time="'24:00:00'", c_timetz="'00:00:00-12:00'",
         c_timestamp="'294276-12-31 23:59:59.999999'",
         c_timestamptz="'0001-01-01 00:00:00+00 BC'", c_interval="'-1 days -02:00:00'",
         c_uuid="'00000000-0000-0000-0000-000000000000'", c_bytea=r"'\x'",
         c_json="'null'", c_jsonb="'null'", c_mood="'sad'",
         c_int_arr="'[2:3]={10,20}'", c_text_arr="'{}'", c_mood_arr="'{ok,NULL,sad}'"),
    # 4: newline, CR, tab, backslash
    dict(id="4", c_text=r"E'line1\r\nline2\ttab\\back'"),
    # 5: the two characters backslash + N must stay text, not become NULL
    dict(id="5", c_text=r"'\N'"),
    # 6: unicode, emoji, quote
    dict(id="6", c_text="'héllo wörld \U0001F600 日本語 it''s'"),
    # 7: NaN / Infinity
    dict(id="7", c_float4="'NaN'", c_float8="'Infinity'", c_numeric="'NaN'"),
    dict(id="8", c_float8="'-Infinity'"),
    # 9: negative zero
    dict(id="9", c_float4="'-0'", c_float8="'-0'"),
    # 10: infinite dates
    dict(id="10", c_date="'infinity'", c_timestamp="'-infinity'", c_timestamptz="'infinity'"),
    # 11: multi-dimensional array
    dict(id="11", c_int_arr="'{{1,2},{3,4}}'"),
]


def insert_rows(conn: psycopg.Connection, rows: list[dict[str, str]]) -> None:
    for r in rows:  # test constants only; no user input reaches this SQL
        conn.execute(f"INSERT INTO matrix ({', '.join(r)}) VALUES ({', '.join(r.values())})")
    conn.commit()


@pytest.fixture
def source_dsn(create_database):
    return create_database("e1_src")


@pytest.fixture
def source(source_dsn):
    conn = connect(source_dsn)
    conn.execute(SETUP_SQL)
    insert_rows(conn, ROWS)
    yield conn
    conn.close()


def test_roundtrip_gives_identical_content_in_a_different_database(source, create_database):
    """Save from one database, restore into a second, fingerprints must match."""
    cols = table_columns(source, "public", "matrix")
    saved = list(capture_rows(source, "public", "matrix", cols))
    assert len(saved) == len(ROWS)

    with connect(create_database("e1_dst")) as target:
        target.execute(SETUP_SQL)
        assert load_rows(target, "public", "matrix", cols, saved) == len(ROWS)
        target.commit()
        restored = list(capture_rows(target, "public", "matrix"))

    assert table_digest(restored) == table_digest(saved)


def test_restored_rows_are_equal_according_to_postgresql_itself(source):
    """Independent check: PostgreSQL's own equality says the copy matches."""
    cols = table_columns(source, "public", "matrix")
    saved = list(capture_rows(source, "public", "matrix", cols))
    source.execute("CREATE TABLE matrix_copy (LIKE matrix)")
    load_rows(source, "public", "matrix_copy", cols, saved)
    # json has no equality operator in PostgreSQL, so compare it as text.
    select = ", ".join(f"{c.name}::text" if c.type_name == "json" else c.name for c in cols)
    for a, b in (("matrix", "matrix_copy"), ("matrix_copy", "matrix")):
        missing = source.execute(
            f"SELECT count(*) FROM (SELECT {select} FROM {a} EXCEPT SELECT {select} FROM {b}) d"
        ).fetchone()[0]
        assert missing == 0, f"rows in {a} not found in {b}"


def test_digest_does_not_depend_on_insert_order(create_database, source):
    expected = table_digest(capture_rows(source, "public", "matrix"))
    with connect(create_database("e1_rev")) as other:
        other.execute(SETUP_SQL)
        insert_rows(other, list(reversed(ROWS)))
        assert table_digest(capture_rows(other, "public", "matrix")) == expected


def test_pinning_makes_output_independent_of_client_settings(source, source_dsn):
    """Without pinning, the same data prints differently; with pinning it does not."""
    odd = psycopg.connect(source_dsn)  # same database, new session, awkward settings
    try:
        for stmt in ("SET DateStyle = 'SQL, DMY'", "SET TimeZone = 'Asia/Tokyo'",
                     "SET IntervalStyle = 'postgres'", "SET bytea_output = 'escape'",
                     "SET extra_float_digits = 3"):
            odd.execute(stmt)
        raw = "COPY (SELECT c_date, c_timestamptz, c_interval, c_bytea FROM matrix WHERE id=1) TO STDOUT"
        with odd.cursor() as cur, cur.copy(raw) as cp:
            unpinned_text = list(cp.rows())
        with source.cursor() as cur, cur.copy(raw) as cp:
            pinned_text = list(cp.rows())
        assert unpinned_text != pinned_text, "settings had no effect; this test proves nothing"

        with pytest.raises(SessionNotPinnedError):
            list(capture_rows(odd, "public", "matrix"))

        pin_session(odd)
        assert table_digest(capture_rows(odd, "public", "matrix")) == \
            table_digest(capture_rows(source, "public", "matrix"))
    finally:
        odd.close()


def test_numeric_scale_is_preserved(create_database):
    """1.0 and 1.00 are equal numbers but different stored values; we keep both."""
    with connect(create_database("e1_num")) as c:
        c.execute("CREATE TABLE n (id int PRIMARY KEY, v numeric)")
        c.execute("INSERT INTO n VALUES (1, '1.0')")
        a = table_digest(capture_rows(c, "public", "n"))
        c.execute("UPDATE n SET v = '1.00'")
        b = table_digest(capture_rows(c, "public", "n"))
    assert a != b


def test_null_and_empty_string_and_backslash_n_are_all_different(create_database):
    with connect(create_database("e1_null")) as c:
        c.execute("CREATE TABLE t (id int PRIMARY KEY, v text)")
        digests = []
        for literal in ("NULL", "''", r"'\N'"):
            c.execute("DELETE FROM t")
            c.execute(f"INSERT INTO t VALUES (1, {literal})")
            digests.append(table_digest(capture_rows(c, "public", "t")))
    assert len(set(digests)) == 3


@pytest.mark.parametrize("ddl, column", [
    ("price money", "price"),
    ("v int4range", "v"),
    ("v positive_int", "v"),
    ("v pair", "v"),
    ("v int GENERATED ALWAYS AS (id * 2) STORED", "v"),
])
def test_unsupported_types_fail_clearly(create_database, ddl, column):
    with connect(create_database("e1_unsup")) as c:
        c.execute("CREATE DOMAIN positive_int AS int CHECK (VALUE > 0)")
        c.execute("CREATE TYPE pair AS (a int, b int)")
        c.execute(f"CREATE TABLE t (id int PRIMARY KEY, {ddl})")
        with pytest.raises(UnsupportedTypeError, match=column):
            list(capture_rows(c, "public", "t"))
