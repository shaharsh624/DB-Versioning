"""Chunks hold PostgreSQL's own COPY lines; prove they load back exactly."""
from __future__ import annotations

import uuid

import psycopg

from pgv.core.chunks import LineDigest, bucket_of, decode_chunk, encode_chunk, make_chunk
from pgv.postgres.connection import connect

DDL = """
CREATE TABLE t (id bigint PRIMARY KEY, s text, b bytea, j jsonb, n numeric, f float8, ts timestamptz);
"""
ROWS = [
    (-3, "tab\there", b"\x00\x01", '{"a": [1, 2]}', "1.00", 0.1, "2024-01-01 12:00:00+05"),
    (0, "new\nline and\rreturn", b"", "null", "-0.0", float("nan"), None),
    (1, "back\\slash \\N not null", None, '"\\u00e9"', "1e-20", float("-inf"), "infinity"),
    (2, "", b"\\", None, None, -0.0, "1999-12-31 23:59:59.999999+00"),
    (3, None, b"\xff" * 10, "{}", "123456789012345678901234567890.123", 1e308, "-infinity"),
    (900, "emoji \U0001F600 and é", b"x", "[]", "NaN", 5e-324, "2000-02-29 00:00:00+00"),
]


def _lines(conn: psycopg.Connection) -> list[bytes]:
    with conn.cursor() as cur, cur.copy("COPY (SELECT * FROM t ORDER BY id) TO STDOUT") as cp:
        return [bytes(m) for m in cp]


def test_chunk_of_copy_lines_restores_exactly(create_database):
    src_dsn, dst_dsn = create_database(), create_database()
    with connect(src_dsn) as src:
        src.execute(DDL)
        with src.cursor() as cur:
            cur.executemany("INSERT INTO t VALUES (%s, %s, %s, %s, %s, %s, %s)", ROWS)
        src.commit()
        lines = _lines(src)

    keys = [r[0] for r in ROWS]
    width = 10
    by_bucket: dict[int, list[int]] = {}
    for i, k in enumerate(keys):
        by_bucket.setdefault(bucket_of(k, width), []).append(i)
    assert sorted(by_bucket) == [-1, 0, 90]          # negative keys land in bucket -1

    blobs = [encode_chunk(make_chunk([uuid.uuid4() for _ in idx], [keys[i] for i in idx],
                                     [lines[i] for i in idx]))
             for _, idx in sorted(by_bucket.items())]
    src_digest = LineDigest()
    for blob in blobs:
        c = decode_chunk(blob)
        src_digest.update(c.data, c.rows)

    with connect(dst_dsn) as dst:
        dst.execute(DDL)
        with dst.cursor() as cur, cur.copy("COPY t FROM STDIN") as cp:
            for blob in blobs:
                cp.write(decode_chunk(blob).data)      # straight to COPY, no parsing
        dst.commit()
        after = _lines(dst)
        assert after == lines
        got = LineDigest()
        got.update(b"".join(after), len(after))
        assert got.hexdigest() == src_digest.hexdigest()
        # and PostgreSQL itself agrees the values are equal, not just the text
        assert dst.execute("SELECT count(*) FROM t").fetchone()[0] == len(ROWS)
        assert dst.execute("SELECT s FROM t WHERE id = 0").fetchone()[0] == "new\nline and\rreturn"
        assert dst.execute("SELECT s IS NULL, b FROM t WHERE id = 3").fetchone() == (True, b"\xff" * 10)
        assert dst.execute("SELECT s FROM t WHERE id = 1").fetchone()[0] == "back\\slash \\N not null"
