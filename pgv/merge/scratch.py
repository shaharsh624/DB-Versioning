"""Building a merge result in an isolated scratch database (decision 29).

1. bare tables from the merged schema (pre-data DDL);
2. COPY every row of the MergePlan (rows lacking a column are loaded without
   it, so PostgreSQL fills in that column's DEFAULT);
3. BEFORE adding any constraint, look for violations with plain SQL, so they
   can be reported as readable conflicts instead of one PostgreSQL error:
     * duplicate values of a primary key or UNIQUE constraint
       (e.g. both branches added "carol@x");
     * foreign keys that point at nothing;
     * rows failing a CHECK;
4. add keys, indexes, CHECKs and foreign keys (PostgreSQL re-validates every
   row; anything the SQL checks could not express, e.g. a unique expression
   index, is caught here and reported with the constraint's name);
5. set every sequence to its merged value.

All in one transaction.  The scratch database is created and dropped by the
caller (merger.py), so the user's working database is never touched here.
"""
from __future__ import annotations

import re

import psycopg
from psycopg import sql

from pgv.merge.three_way import MergeConflict, MergePlan, _split_idents, foreign_keys
from pgv.postgres.connection import ensure_pinned
from pgv.postgres.ddl import check_extension_members, post_data, pre_data, require_server_features
from pgv.postgres.schema import pin_search_path

MAX_REPORTED = 20          # per constraint: enough to act on, without flooding the screen

_UNIQUE_RE = re.compile(r"^(?:UNIQUE|PRIMARY KEY)(?: NULLS NOT DISTINCT)? \((.+?)\)")
_ATTACH_RE = re.compile(r'^ALTER TABLE "[^"]+"\."([^"]+)" ATTACH PARTITION')
_CHECK_RE = re.compile(r"^CHECK \((.*)\)(?: NO INHERIT)?$", re.S)


def build(plan: MergePlan, conn: psycopg.Connection) -> list[MergeConflict]:
    """Load the plan into the (empty) database behind `conn`.  Returns the
    constraint conflicts found; when the list is not empty, NOTHING is kept
    (the transaction is rolled back)."""
    ensure_pinned(conn)
    schema = plan.schema
    conn.commit()
    conflicts: list[MergeConflict] = []
    try:
        with conn.transaction():
            require_server_features(conn, schema)
            pin_search_path(conn, schema.name)
            for stmt in pre_data(schema):
                try:
                    conn.execute(stmt)
                except psycopg.errors.InvalidObjectDefinition as exc:
                    # decision 72: partitions that each side added are fine alone but overlap together
                    m = _ATTACH_RE.search(stmt.as_string(conn))
                    conflicts.append(MergeConflict(
                        "partition", f"{schema.name}.{m.group(1)}" if m else schema.name, None,
                        f"the merged partitions do not fit together ({exc.sqlstate}: {exc.diag.message_primary}); "
                        f"drop or change one of them on one branch"))
                    raise _Abort() from None
            check_extension_members(conn, schema)      # decision 71
            for q in plan.tables:
                try:
                    with conn.transaction():   # a savepoint: a DOMAIN rule is checked while loading
                        _load(plan, q, conn)
                except psycopg.errors.IntegrityError as exc:
                    if exc.sqlstate == "23514" and exc.diag.constraint_name is None:
                        # decision 72: a merged row that no partition accepts (no DEFAULT partition, and
                        # its partition key falls outside every bound)
                        conflicts.append(MergeConflict(
                            "constraint", q, None, f"a merged row fits no partition of {q} "
                            f"({exc.sqlstate}: {exc.diag.message_primary}); add a partition that covers it"))
                        continue
                    conflicts.append(MergeConflict(
                        "constraint", q, None, f"domain rule {exc.diag.constraint_name or '?'} fails on the merged "
                        f"data ({exc.sqlstate}: {exc.diag.message_primary})"))
                except psycopg.errors.DataError as exc:      # e.g. an edited value that is not of the column's type
                    conflicts.append(MergeConflict(
                        "invalid value", q, None, f"PostgreSQL refused a merged value ({exc.sqlstate}: "
                        f"{exc.diag.message_primary}; column {exc.diag.column_name or '?'})"))
            if conflicts:
                raise _Abort()
            conflicts = check_constraints(plan, conn)
            if conflicts:
                raise _Abort()
            for stmt in post_data(schema):
                try:
                    with conn.transaction():                     # a savepoint, to name the failing constraint
                        conn.execute(stmt)
                except psycopg.errors.IntegrityError as exc:
                    conflicts.append(MergeConflict("constraint", schema.name, None,
                                                   f"{_statement_name(stmt, conn)} fails on the merged data "
                                                   f"({exc.sqlstate}: {exc.diag.message_primary})"))
            if conflicts:
                raise _Abort()
            for n, s in plan.sequences.items():
                conn.execute("SELECT setval(%s::regclass, %s, %s)", (n, s.last_value, s.is_called))
    except _Abort:
        pass
    return conflicts


def _load(plan: MergePlan, q: str, conn: psycopg.Connection) -> None:
    for cols, rows in plan.batches(q):
        with conn.cursor() as cur, cur.copy(sql.SQL("COPY {} ({}) FROM STDIN").format(
                sql.Identifier(*q.split(".", 1)), sql.SQL(", ").join(map(sql.Identifier, cols)))) as cp:
            for _, _, line in rows:
                cp.write(line)


class _Abort(Exception):
    """Leave the transaction (rolling it back) after collecting conflicts."""


def _statement_name(stmt: sql.Composable, conn: psycopg.Connection) -> str:
    text = stmt.as_string(conn)
    m = re.search(r"ADD CONSTRAINT (\S+)|CREATE (?:UNIQUE )?INDEX (\S+)", text)
    return f"constraint {next(g for g in m.groups() if g)}" if m else text[:60]


def check_constraints(plan: MergePlan, conn: psycopg.Connection) -> list[MergeConflict]:
    schema = plan.schema
    out: list[MergeConflict] = []
    fks = foreign_keys(schema)
    for t in schema.tables.values():
        q = schema.qualified(t.name)
        tbl = sql.Identifier(schema.name, t.name)
        # a row is reported by its primary key, as text: (a,b) for composite keys
        def key_of(alias: str | None = None) -> sql.Composable:
            cols = [sql.Identifier(alias, c) if alias else sql.Identifier(c) for c in t.pk]
            return cols[0] if len(cols) == 1 else sql.SQL("row({})::text").format(sql.SQL(", ").join(cols))
        pk = key_of()
        for c in t.constraints:
            if c.kind in ("p", "u"):
                m = _UNIQUE_RE.match(c.definition)
                if not m:
                    continue                                   # left to PostgreSQL in post-data
                cols = _split_idents(m.group(1))
                nulls_distinct = "NULLS NOT DISTINCT" not in c.definition and c.kind == "u"
                where = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(
                    sql.SQL("{} IS NOT NULL").format(sql.Identifier(x)) for x in cols) if nulls_distinct else sql.SQL("")
                rows = conn.execute(sql.SQL("SELECT array_agg({pk} ORDER BY {pk}) FROM {t}{w} GROUP BY {cols} "
                                            "HAVING count(*) > 1 LIMIT {n}").format(
                    pk=pk, t=tbl, w=where, cols=sql.SQL(", ").join(map(sql.Identifier, cols)),
                    n=sql.Literal(MAX_REPORTED))).fetchall()
                for (keys,) in rows:
                    out.append(MergeConflict("duplicate value", q, None,
                                             f"{c.name}: rows {list(keys)} have the same {', '.join(cols)}",
                                             columns=tuple(cols)))
            elif c.kind == "c":
                m = _CHECK_RE.match(c.definition)
                if not m:
                    continue
                rows = conn.execute(sql.SQL("SELECT {pk} FROM {t} WHERE NOT coalesce(({e}), true) "
                                            "ORDER BY 1 LIMIT {n}").format(
                    pk=pk, t=tbl, e=sql.SQL(m.group(1)), n=sql.Literal(MAX_REPORTED))).fetchall()
                if rows:
                    out.append(MergeConflict("check failed", q, None,
                                             f"{c.name}: rows {[r[0] for r in rows]} violate {c.definition}"))
        for fk in fks[q]:
            ref_t = schema.tables[fk.target.split(".", 1)[1]]
            # MATCH SIMPLE (PostgreSQL's default): a row with ANY NULL in the foreign key is not checked
            on = sql.SQL(" AND ").join(sql.SQL("p.{} = c.{}").format(sql.Identifier(r), sql.Identifier(l))
                                       for l, r in zip(fk.columns, ref_t.pk))
            notnull = sql.SQL(" AND ").join(sql.SQL("c.{} IS NOT NULL").format(sql.Identifier(l)) for l in fk.columns)
            shown = (sql.SQL("c.{}").format(sql.Identifier(fk.columns[0])) if len(fk.columns) == 1 else
                     sql.SQL("row({})::text").format(sql.SQL(", ").join(sql.SQL("c.{}").format(sql.Identifier(l))
                                                                         for l in fk.columns)))
            rows = conn.execute(sql.SQL(
                "SELECT {pk}, {shown} FROM {t} c LEFT JOIN {rt} p ON {on} "
                "WHERE {nn} AND p.{rpk} IS NULL ORDER BY 1 LIMIT {n}").format(
                pk=key_of("c"), shown=shown, t=tbl, rt=sql.Identifier(schema.name, ref_t.name), on=on, nn=notnull,
                rpk=sql.Identifier(ref_t.pk[0]), n=sql.Literal(MAX_REPORTED))).fetchall()
            if rows:
                out.append(MergeConflict("dangling reference", q, None,
                                         f"{', '.join(fk.columns)}: rows {[r[0] for r in rows]} point at missing "
                                         f"{fk.target} {[r[1] for r in rows]}", columns=fk.columns))
    return out
