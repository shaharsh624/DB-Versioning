"""The Patent / Trademark / Staff / Allocated Staff scenario from context.md.

Each allocation row stores a human-readable `note` ("staff=Bob|ref=Trademark-3")
written at insert time.  After any merge, a plain SQL join can check that every
allocation still points at the staff member and patent/trademark its note
names.  That is an oracle independent of pgv's own logic.
"""
from __future__ import annotations

import psycopg

SCHEMA_SQL = """
CREATE TABLE staff (
  id   serial PRIMARY KEY,
  name text NOT NULL UNIQUE,
  role text NOT NULL DEFAULT 'junior');
CREATE TABLE patent    (id serial PRIMARY KEY, title text NOT NULL);
CREATE TABLE trademark (id serial PRIMARY KEY, title text NOT NULL);
CREATE TABLE allocated_staff (
  id           serial PRIMARY KEY,
  staff_id     int NOT NULL REFERENCES staff(id),
  patent_id    int REFERENCES patent(id),
  trademark_id int REFERENCES trademark(id),
  note         text NOT NULL,
  CHECK (num_nonnulls(patent_id, trademark_id) = 1));
"""

# 7 staff (staff 7 has no allocations), 40 patents (patent 40 unused),
# 50 trademarks, 80 allocations.
BASE_DATA_SQL = """
INSERT INTO staff(name) SELECT 'Staff-' || g FROM generate_series(1, 7) g;
INSERT INTO patent(title) SELECT 'Patent-' || g FROM generate_series(1, 40) g;
INSERT INTO trademark(title) SELECT 'Trademark-' || g FROM generate_series(1, 50) g;
INSERT INTO allocated_staff(staff_id, patent_id, trademark_id, note)
SELECT s,
       CASE WHEN g % 2 = 0 THEN p END,
       CASE WHEN g % 2 = 1 THEN t END,
       'staff=Staff-' || s || '|ref=' || CASE WHEN g % 2 = 0 THEN 'Patent-' || p ELSE 'Trademark-' || t END
FROM (SELECT g, (g % 6) + 1 AS s, (g % 40) + 1 AS p, (g % 50) + 1 AS t FROM generate_series(1, 80) g) x;
"""

TABLES = ("staff", "patent", "trademark", "allocated_staff")


def build_base(conn: psycopg.Connection) -> None:
    conn.execute(SCHEMA_SQL)
    conn.execute(BASE_DATA_SQL)
    conn.commit()


def counts(conn: psycopg.Connection) -> dict[str, int]:
    return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}


def add_staff(conn, name: str, role: str = "junior") -> int:
    return conn.execute("INSERT INTO staff(name, role) VALUES (%s, %s) RETURNING id", (name, role)).fetchone()[0]


def add_item(conn, table: str, title: str) -> int:
    return conn.execute(f"INSERT INTO {table}(title) VALUES (%s) RETURNING id", (title,)).fetchone()[0]


def allocate(conn, staff_name: str, kind: str, ref_title: str) -> int:
    """kind is 'patent' or 'trademark'.  The note records the INTENDED relationship."""
    col = f"{kind}_id"
    return conn.execute(
        f"INSERT INTO allocated_staff(staff_id, {col}, note) "
        f"SELECT s.id, r.id, 'staff=' || s.name || '|ref=' || r.title "
        f"FROM staff s, {kind} r WHERE s.name = %s AND r.title = %s RETURNING id",
        (staff_name, ref_title)).fetchone()[0]


def branch_a_work(conn) -> None:
    """Person A: 1 staff, 5 patents, 15 allocations (5 use the new staff + new patents)."""
    add_staff(conn, "Alice")
    for i in range(1, 6):
        add_item(conn, "patent", f"A-Patent-{i}")
    for i in range(1, 6):
        allocate(conn, "Alice", "patent", f"A-Patent-{i}")
    for i in range(1, 11):
        allocate(conn, f"Staff-{i % 6 + 1}", "patent", f"Patent-{2 * i - 1}")
    conn.commit()


def branch_b_work(conn) -> None:
    """Person B: 1 staff, 7 trademarks, 20 allocations (5 use the new staff + new trademarks)."""
    add_staff(conn, "Bob")
    for i in range(1, 8):
        add_item(conn, "trademark", f"B-Trademark-{i}")
    for i in range(1, 6):
        allocate(conn, "Bob", "trademark", f"B-Trademark-{i}")
    for i in range(1, 16):
        allocate(conn, f"Staff-{i % 6 + 1}", "trademark", f"Trademark-{2 * i}")
    conn.commit()


ORACLE_SQL = """
SELECT count(*)
FROM allocated_staff a
JOIN staff s ON s.id = a.staff_id
LEFT JOIN patent p ON p.id = a.patent_id
LEFT JOIN trademark t ON t.id = a.trademark_id
WHERE a.note = 'staff=' || s.name || '|ref=' || coalesce(p.title, t.title)
"""


def assert_all_relationships_correct(conn) -> None:
    """Every allocation still points at the staff and item its note names."""
    total = conn.execute("SELECT count(*) FROM allocated_staff").fetchone()[0]
    good = conn.execute(ORACLE_SQL).fetchone()[0]
    assert good == total, f"{total - good} of {total} allocations point at the wrong record"
