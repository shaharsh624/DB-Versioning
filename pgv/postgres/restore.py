"""Loading a Snapshot into a real database and verifying the result.

(E3/E4 version: the target already has the right tables/constraints, e.g.
cloned from a template.  Full schema restore comes in Phase 1.)

PostgreSQL itself enforces every primary/foreign/unique/check constraint
while loading, so a bad merge result fails here, before anything is published.

Load order
  * Parents are loaded before children.
  * A table referencing ITSELF needs nothing special: PostgreSQL checks
    foreign keys at the end of the COPY statement, not row by row.
  * Tables referencing each other in a CYCLE have no valid order.  For those
    foreign keys only, we drop the constraint, load, and ADD it back with its
    original definition.  ADD CONSTRAINT re-validates every row, so nothing
    unchecked survives, and because PostgreSQL DDL is transactional, any
    failure rolls the drop back too.
"""
from __future__ import annotations

from dataclasses import dataclass

import psycopg
from psycopg import sql

from pgv.errors import DataIntegrityError
from pgv.identity.model import Snapshot
from pgv.postgres.catalog import ForeignKey, TableMeta
from pgv.postgres.connection import ensure_pinned
from pgv.postgres.serialization import capture_rows, load_rows, table_digest


@dataclass(frozen=True)
class LoadPlan:
    order: list[str]                              # tables, parents first
    broken: list[tuple[str, ForeignKey]]          # cyclic foreign keys to drop and re-add


def _strongly_connected_components(graph: dict[str, list[str]]) -> dict[str, int]:
    """Tarjan's algorithm. Returns node -> component number."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    comp: dict[str, int] = {}
    counter = [0]

    def visit(v: str) -> None:
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in graph[v]:
            if w not in index:
                visit(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            n = len(set(comp.values()))
            while True:
                w = stack.pop()
                on_stack.discard(w)
                comp[w] = n
                if w == v:
                    break

    for v in sorted(graph):
        if v not in index:
            visit(v)
    return comp


def plan_load(metas: dict[str, TableMeta]) -> LoadPlan:
    graph = {k: sorted({fk.ref_key for fk in m.foreign_keys if fk.ref_key != k and fk.ref_key in metas})
             for k, m in metas.items()}
    comp = _strongly_connected_components(graph)
    broken = [(k, fk) for k, m in sorted(metas.items()) for fk in m.foreign_keys
              if fk.ref_key != k and fk.ref_key in metas and comp[k] == comp[fk.ref_key]]
    broken_ids = {(k, fk.name) for k, fk in broken}
    deps = {k: {fk.ref_key for fk in m.foreign_keys
                if fk.ref_key != k and fk.ref_key in metas and (k, fk.name) not in broken_ids}
            for k, m in metas.items()}
    order: list[str] = []
    while deps:
        ready = sorted(k for k, d in deps.items() if not d)
        assert ready, "internal error: cycle left after breaking strongly connected components"
        order.extend(ready)
        for k in ready:
            del deps[k]
        for d in deps.values():
            d.difference_update(ready)
    return LoadPlan(order, broken)


def load_snapshot(conn: psycopg.Connection, snapshot: Snapshot) -> None:
    """Replace the content of the target tables with the snapshot, all or nothing."""
    ensure_pinned(conn)
    plan = plan_load(snapshot.meta)
    try:
        with conn.transaction():
            definitions: list[tuple[TableMeta, ForeignKey, str]] = []
            for key, fk in plan.broken:
                m = snapshot.meta[key]
                row = conn.execute(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = (quote_ident(%s) || '.' || quote_ident(%s))::regclass AND conname = %s",
                    (m.schema, m.name, fk.name)).fetchone()
                if row is None:
                    raise DataIntegrityError(f"foreign key {fk.name} not found on {key}")
                definitions.append((m, fk, row[0]))
                conn.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                    sql.Identifier(m.schema, m.name), sql.Identifier(fk.name)))

            conn.execute(sql.SQL("TRUNCATE {}").format(sql.SQL(", ").join(
                sql.Identifier(snapshot.meta[k].schema, snapshot.meta[k].name) for k in plan.order)))
            for key in plan.order:
                m = snapshot.meta[key]
                recs = sorted(snapshot.tables[key].values(), key=lambda r: r.pk)
                load_rows(conn, m.schema, m.name, m.columns, (r.values for r in recs))

            for m, fk, definition in definitions:      # re-validates all rows
                conn.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} ").format(
                    sql.Identifier(m.schema, m.name), sql.Identifier(fk.name)) + sql.SQL(definition))

            for seq, state in snapshot.sequences.items():
                s, n = seq.split(".", 1)
                conn.execute("SELECT setval((quote_ident(%s) || '.' || quote_ident(%s))::regclass, %s, %s)",
                             (s, n, state.last_value, state.is_called))
            verify_loaded(conn, snapshot)
    except Exception:
        conn.rollback()
        raise


def verify_loaded(conn: psycopg.Connection, snapshot: Snapshot) -> None:
    """Re-read what is now in the database and compare fingerprints."""
    for key, m in snapshot.meta.items():
        want = table_digest(r.values for r in snapshot.tables[key].values())
        got = table_digest(capture_rows(conn, m.schema, m.name, m.columns))
        if want != got:
            raise DataIntegrityError(f"{key}: data in the database differs from the snapshot after load")
