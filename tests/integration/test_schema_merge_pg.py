"""Schema merge on real captured schemas: the merged schema can be built by PostgreSQL."""
from __future__ import annotations

from pgv.core.schema_merge import merge_schemas
from pgv.postgres.connection import connect
from pgv.postgres.ddl import post_data, pre_data
from pgv.postgres.schema import capture_schema, encode_schema, pin_search_path

BASE = """CREATE TYPE mood AS ENUM ('sad', 'ok');
          CREATE TABLE staff (id serial PRIMARY KEY, name text NOT NULL);
          CREATE TABLE patent (id serial PRIMARY KEY, title text, owner_id int REFERENCES staff)"""


def captured(dsn):
    with connect(dsn) as c:
        s = capture_schema(c).schema
        c.rollback()
        return s


def test_real_disjoint_changes_merge_into_a_buildable_schema(create_database):
    base, ours, theirs, target = (create_database(p) for p in ("pgv_sm_b", "pgv_sm_o", "pgv_sm_t", "pgv_sm_x"))
    for dsn in (base, ours, theirs):
        with connect(dsn) as c:
            c.execute(BASE)
            c.commit()
    with connect(ours) as c:
        c.execute("ALTER TABLE staff ADD COLUMN email text UNIQUE; CREATE INDEX patent_title ON patent (title)")
        c.commit()
    with connect(theirs) as c:
        c.execute("ALTER TABLE staff ADD COLUMN m mood DEFAULT 'ok';"
                  "CREATE TABLE trademark (id serial PRIMARY KEY, staff_id int REFERENCES staff);"
                  "ALTER TABLE patent ADD CHECK (length(title) > 0)")
        c.commit()
    merged, conflicts = merge_schemas(captured(base), captured(ours), captured(theirs))
    assert conflicts == []
    with connect(target) as c:
        with c.transaction():
            pin_search_path(c, "public")
            for stmt in pre_data(merged) + post_data(merged):
                c.execute(stmt)
    assert encode_schema(captured(target)) == encode_schema(merged)
    assert [col.name for col in merged.tables["staff"].columns] == ["id", "name", "email", "m"]
    assert {"trademark_id_seq", "staff_id_seq", "patent_id_seq"} <= set(merged.sequences)
