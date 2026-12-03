"""SQL that recreates a captured schema, in two phases (decision 15).

PRE-DATA (before any row is loaded): the schema itself, enum types, standalone
and serial sequences, and BARE tables: columns with their types, defaults,
NOT NULL and identity settings, but no keys, indexes or other constraints.

POST-DATA (after loading): sequence ownership, primary/unique/exclusion keys,
the other indexes, CHECK constraints, and foreign keys last.

Why split it like this (measured in E6): loading rows into a table that has no
indexes is ~4x faster, because building an index once over sorted data is much
cheaper than updating it row by row.  Adding a constraint afterwards also makes
PostgreSQL re-check EVERY row, so nothing unchecked survives.  And foreign keys
added after all tables are loaded need no load order at all, so tables that
reference each other in a cycle need no special handling.

Every statement is meant to run inside ONE transaction with search_path set to
the schema (PostgreSQL DDL is transactional: if anything fails, all of it is
undone).  Definitions printed by PostgreSQL itself (CHECK expressions, index
definitions, defaults) are used verbatim; names we build ourselves are quoted
with psycopg's sql.Identifier so odd names ("Order Items") are safe.

Trust note: definitions are SQL text from the stored schema object.  Its hash is
checked on read, so it cannot be damaged by accident, but a repository is
trusted the way a pg_dump file is: only restore repositories you trust.
"""
from __future__ import annotations

from psycopg import sql

from pgv.errors import UnsupportedSchemaError
from pgv.postgres.objects import ordered
from pgv.postgres.schema import GeneratedColumn, Schema, Sequence

_KIND_ORDER = {"p": 0, "u": 1, "x": 2}        # keys first; CHECK and FK are emitted separately


def require_server_features(conn, schema: Schema) -> None:
    """Refuse, before anything is created, a schema the target server cannot build (decision 70:
    VIRTUAL generated columns exist only on PostgreSQL 18+)."""
    major = int(conn.execute("SHOW server_version_num").fetchone()[0]) // 10000
    virtual = sorted(f"{t.name}.{g.name}" for t in schema.tables.values() for g in t.generated if g.kind == "virtual")
    if virtual and major < 18:
        raise UnsupportedSchemaError(schema.name, [
            f"column {c}: a VIRTUAL generated column needs PostgreSQL 18 or later (this server is {major})"
            for c in virtual])


def _sequence_options(s: Sequence, *, with_type: bool) -> sql.Composed:
    parts = []
    if with_type:
        parts.append(sql.SQL("AS ") + sql.SQL(s.data_type))      # data_type is validated: smallint/integer/bigint
    parts.append(sql.SQL("INCREMENT BY {} MINVALUE {} MAXVALUE {} START WITH {} CACHE {} ").format(
        sql.Literal(s.increment), sql.Literal(s.min_value), sql.Literal(s.max_value), sql.Literal(s.start),
        sql.Literal(s.cache)))
    parts.append(sql.SQL("CYCLE" if s.cycle else "NO CYCLE"))
    return sql.SQL(" ").join(parts)


def pre_data(schema: Schema) -> list[sql.Composable]:
    ns = schema.name
    out: list[sql.Composable] = [sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(ns))]
    for name, labels in schema.enums.items():
        out.append(sql.SQL("CREATE TYPE {} AS ENUM ({})").format(
            sql.Identifier(ns, name), sql.SQL(", ").join(sql.Literal(lbl) for lbl in labels)))
    # composite and range types (decision 56): after the enums, before everything that may use them
    out += [sql.SQL(s) for o in ordered(schema.objects, "types") for s in o.create]
    if any(o.kind == "function" for o in schema.objects.values()):
        # like pg_dump: a function body may mention tables that are created later
        out.append(sql.SQL("SET LOCAL check_function_bodies = off"))
    out += [sql.SQL(s) for o in ordered(schema.objects, "first") for s in o.create]
    for d in schema.domains.values():          # complete: COPY checks each value while loading
        stmt = sql.SQL("CREATE DOMAIN {} AS ").format(sql.Identifier(ns, d.name)) + sql.SQL(d.base_type)
        if d.default is not None:
            stmt += sql.SQL(" DEFAULT ") + sql.SQL(d.default)
        if d.not_null:
            stmt += sql.SQL(" NOT NULL")
        for cname, cdef in d.checks:
            stmt += sql.SQL(" CONSTRAINT {} ").format(sql.Identifier(cname)) + sql.SQL(cdef)
        out.append(stmt)
    out += [sql.SQL(s) for o in ordered(schema.objects, "before tables") for s in o.create]
    for seq in schema.sequences.values():
        if not seq.identity:
            out.append(sql.SQL("CREATE SEQUENCE {} ").format(sql.Identifier(ns, seq.name))
                       + _sequence_options(seq, with_type=True))
    identity_seq = {s.owned_by: s for s in schema.sequences.values() if s.identity and s.owned_by}
    for table in schema.tables.values():
        cols = []
        for c in table.column_order():
            if isinstance(c, GeneratedColumn):     # decision 70: recreated from its formula, at its position
                col = sql.SQL("{} ").format(sql.Identifier(c.name)) + sql.SQL(c.type) + sql.SQL(
                    " GENERATED ALWAYS AS (") + sql.SQL(c.expression) + sql.SQL(") ") + sql.SQL(c.kind.upper())
                if c.not_null:
                    col += sql.SQL(" NOT NULL")
                cols.append(col)
                continue
            col = sql.SQL("{} ").format(sql.Identifier(c.name)) + sql.SQL(c.type)
            if c.identity:
                seq = identity_seq.get((table.name, c.name))
                if seq is None:
                    raise ValueError(f"identity column {table.name}.{c.name} has no captured sequence")
                col += sql.SQL(" GENERATED {} AS IDENTITY (SEQUENCE NAME {} ").format(
                    sql.SQL("ALWAYS" if c.identity == "always" else "BY DEFAULT"), sql.Identifier(ns, seq.name)
                ) + _sequence_options(seq, with_type=False) + sql.SQL(")")
            elif c.default is not None:
                col += sql.SQL(" DEFAULT ") + sql.SQL(c.default)
            if c.not_null:
                col += sql.SQL(" NOT NULL")
            cols.append(col)
        out.append(sql.SQL("CREATE TABLE {} ({})").format(sql.Identifier(ns, table.name), sql.SQL(", ").join(cols)))
    return out


def post_data(schema: Schema, *, objects: bool = True) -> list[sql.Composable]:
    """`objects=False` (in-place reload): only the table keys, indexes, CHECKs and foreign keys."""
    ns = schema.name
    out: list[sql.Composable] = []
    for seq in schema.sequences.values():
        if seq.owned_by and not seq.identity:
            t, c = seq.owned_by
            out.append(sql.SQL("ALTER SEQUENCE {} OWNED BY {}").format(
                sql.Identifier(ns, seq.name), sql.Identifier(ns, t, c)))

    def add(table: str, name: str, definition: str) -> sql.Composable:
        return sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} ").format(
            sql.Identifier(ns, table), sql.Identifier(name)) + sql.SQL(definition)

    tables = list(schema.tables.values())
    for t in tables:                                  # 1. primary keys, unique, exclusion
        for c in sorted((c for c in t.constraints if c.kind in _KIND_ORDER), key=lambda c: (_KIND_ORDER[c.kind], c.name)):
            out.append(add(t.name, c.name, c.definition))
    for t in tables:                                  # 2. other indexes
        for i in t.indexes:
            out.append(sql.SQL(i.definition))
    for t in tables:                                  # 3. CHECK constraints
        for c in t.constraints:
            if c.kind == "c":
                out.append(add(t.name, c.name, c.definition))
    for t in tables:                                  # 4. foreign keys: every referenced key exists by now
        for c in t.constraints:
            if c.kind == "f":
                out.append(add(t.name, c.name, c.definition))
    if objects:
        # 5. views, materialized views (empty for now) and BEGIN ATOMIC functions, dependencies first.
        #    AFTER the keys: a view may rely on a primary key (SELECT id, name ... GROUP BY id is only
        #    valid while id is the key).  Found by a 4f test; before, such a view failed to restore.
        out += [sql.SQL(s) for o in ordered(schema.objects, "after tables") for s in o.create]
        out += late_objects(schema)
    return out


def late_objects(schema: Schema) -> list[sql.Composable]:
    """After the data: 6. fill the materialized views (dependencies first); 7. their indexes,
    row-level security, policies, triggers (they never fire on loaded rows) and comments."""
    out = [sql.SQL(s) for o in ordered(schema.objects, "after tables") for s in o.refresh]
    out += [sql.SQL(s) for o in ordered(schema.objects, "after data") for s in o.create]
    return out
