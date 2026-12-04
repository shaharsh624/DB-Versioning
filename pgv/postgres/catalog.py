"""Reading table structure from PostgreSQL's system catalogs."""
from __future__ import annotations

from dataclasses import dataclass

import psycopg


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    type_sql: str          # as PostgreSQL prints it, e.g. numeric(10,2)
    type_name: str         # internal name, e.g. numeric, int4, _int4 for arrays
    type_kind: str         # pg_type.typtype: b=base e=enum d=domain c=composite r=range
    is_array: bool
    elem_type_name: str | None
    elem_type_kind: str | None
    not_null: bool
    is_generated: bool
    type_extension: str | None = None   # the extension that created the (element) type, if any (decision 71)


_COLUMNS_SQL = """
SELECT a.attname,
       format_type(a.atttypid, a.atttypmod),
       t.typname, t.typtype, (t.typcategory = 'A'),
       et.typname, et.typtype,
       a.attnotnull, (a.attgenerated <> ''),
       (SELECT x.extname FROM pg_depend e JOIN pg_extension x ON x.oid = e.refobjid
        WHERE e.classid = 'pg_type'::regclass AND e.objid = coalesce(et.oid, t.oid)
          AND e.refclassid = 'pg_extension'::regclass AND e.deptype = 'e')
FROM pg_attribute a
JOIN pg_class c      ON c.oid = a.attrelid
JOIN pg_namespace n  ON n.oid = c.relnamespace
JOIN pg_type t       ON t.oid = a.atttypid
LEFT JOIN pg_type et ON et.oid = t.typelem AND t.typcategory = 'A'
WHERE n.nspname = %s AND c.relname = %s AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum
"""


def table_columns(conn: psycopg.Connection, schema: str, table: str) -> list[ColumnInfo]:
    rows = conn.execute(_COLUMNS_SQL, (schema, table)).fetchall()
    if not rows:
        raise LookupError(f"table {schema}.{table} not found (or has no columns)")
    return [ColumnInfo(*r) for r in rows]


@dataclass(frozen=True)
class ForeignKey:
    name: str
    columns: tuple[str, ...]
    ref_schema: str
    ref_table: str
    ref_columns: tuple[str, ...]
    on_update: str   # pg_constraint.confupdtype: a=no action r=restrict c=cascade n=set null d=set default
    on_delete: str

    @property
    def ref_key(self) -> str:
        return f"{self.ref_schema}.{self.ref_table}"


@dataclass(frozen=True)
class TableMeta:
    schema: str
    name: str
    columns: tuple[ColumnInfo, ...]
    pk_columns: tuple[str, ...]
    foreign_keys: tuple[ForeignKey, ...]
    pk_sequence: tuple[str, str] | None   # (schema, name) of the sequence owning a single-column PK

    @property
    def key(self) -> str:
        return f"{self.schema}.{self.name}"

    @property
    def has_int_pk(self) -> bool:
        if len(self.pk_columns) != 1:
            return False
        col = next(c for c in self.columns if c.name == self.pk_columns[0])
        return col.type_name in ("int2", "int4", "int8")


_ATTNAMES = """ARRAY(SELECT a.attname::text
                 FROM unnest({keys}) WITH ORDINALITY k(attnum, ord)
                 JOIN pg_attribute a ON a.attrelid = {rel} AND a.attnum = k.attnum
                 ORDER BY k.ord)"""

_PK_SQL = f"""
SELECT {_ATTNAMES.format(keys="con.conkey", rel="con.conrelid")}
FROM pg_constraint con
JOIN pg_class c ON c.oid = con.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE con.contype = 'p' AND n.nspname = %s AND c.relname = %s
"""

_FK_SQL = f"""
SELECT con.conname,
       {_ATTNAMES.format(keys="con.conkey", rel="con.conrelid")},
       rn.nspname, rc.relname,
       {_ATTNAMES.format(keys="con.confkey", rel="con.confrelid")},
       con.confupdtype::text, con.confdeltype::text
FROM pg_constraint con
JOIN pg_class c   ON c.oid = con.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_class rc  ON rc.oid = con.confrelid
JOIN pg_namespace rn ON rn.oid = rc.relnamespace
WHERE con.contype = 'f' AND n.nspname = %s AND c.relname = %s
ORDER BY con.conname
"""

_SERIAL_SQL = """
SELECT n.nspname, c.relname
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.oid = pg_get_serial_sequence(quote_ident(%s) || '.' || quote_ident(%s), %s)::regclass
"""

# Fallback for a key whose DEFAULT is nextval('some_sequence') where the
# sequence is NOT owned by the column (e.g. one sequence shared by two tables).
_DEFAULT_SEQ_SQL = """
SELECT sn.nspname, s.relname
FROM pg_attrdef d
JOIN pg_class t       ON t.oid = d.adrelid
JOIN pg_namespace tn  ON tn.oid = t.relnamespace
JOIN pg_attribute a   ON a.attrelid = d.adrelid AND a.attnum = d.adnum
JOIN pg_depend dep    ON dep.classid = 'pg_attrdef'::regclass AND dep.objid = d.oid
                     AND dep.refclassid = 'pg_class'::regclass AND dep.deptype = 'n'
JOIN pg_class s       ON s.oid = dep.refobjid AND s.relkind = 'S'
JOIN pg_namespace sn  ON sn.oid = s.relnamespace
WHERE tn.nspname = %s AND t.relname = %s AND a.attname = %s
"""


def list_sequences(conn: psycopg.Connection, schema: str) -> list[tuple[str, str]]:
    """Every sequence in the schema: serial, identity, shared and standalone."""
    rows = conn.execute(
        "SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relkind = 'S' ORDER BY c.relname", (schema,)).fetchall()
    return [(r[0], r[1]) for r in rows]


def list_tables(conn: psycopg.Connection, schema: str) -> list[str]:
    rows = conn.execute(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = %s AND c.relkind = 'r' ORDER BY c.relname", (schema,)).fetchall()
    return [r[0] for r in rows]


def load_table_meta(conn: psycopg.Connection, schema: str, table: str) -> TableMeta:
    columns = tuple(table_columns(conn, schema, table))
    pk_row = conn.execute(_PK_SQL, (schema, table)).fetchone()
    pk_columns = tuple(pk_row[0]) if pk_row else ()
    fks = tuple(ForeignKey(r[0], tuple(r[1]), r[2], r[3], tuple(r[4]), r[5], r[6])
                for r in conn.execute(_FK_SQL, (schema, table)).fetchall())
    seq = None
    if len(pk_columns) == 1:
        row = conn.execute(_SERIAL_SQL, (schema, table, pk_columns[0])).fetchone()
        if row is None:
            rows = conn.execute(_DEFAULT_SEQ_SQL, (schema, table, pk_columns[0])).fetchall()
            row = rows[0] if len(rows) == 1 else None
        seq = (row[0], row[1]) if row else None
    return TableMeta(schema, table, columns, pk_columns, fks, seq)
