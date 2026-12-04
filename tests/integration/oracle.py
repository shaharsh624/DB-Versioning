"""An oracle INDEPENDENT of pgv's own code, for the acceptance tests.

pgv compares COPY lines and its own schema description.  If both pgv's capture
and its comparison had the same bug, its own checks could agree with each
other and still be wrong.  So the acceptance tests judge results with
different tools:
  * data: PostgreSQL's record text (`t::text`) per row, hashed with md5 by the
    server, not COPY text hashed by Python;
  * schema: information_schema plus pg_indexes / pg_sequences views, not
    pgv's catalog queries;
  * behaviour: the same probe statements run against two databases must give
    the same results or the same error codes (SQLSTATE).
"""
from __future__ import annotations

import psycopg
from psycopg import sql

from pgv.postgres.connection import connect


def data_fingerprint(dsn: str, schema: str = "public") -> dict[str, tuple[int, str]]:
    with connect(dsn) as c:
        tables = [r[0] for r in c.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = %s AND table_type = 'BASE TABLE' "
            "ORDER BY 1", (schema,))]
        out = {}
        for t in tables:
            out[t] = tuple(c.execute(sql.SQL(
                "SELECT count(*), md5(coalesce(string_agg(t::text, E'\\n' ORDER BY t::text), '')) FROM {} t"
            ).format(sql.Identifier(schema, t))).fetchone())
        return out


def schema_fingerprint(dsn: str, schema: str = "public") -> dict[str, list]:
    with connect(dsn) as c:
        def q(query: str) -> list:
            return [tuple(r) for r in c.execute(query, {"s": schema}).fetchall()]
        return {
            "columns": q("""SELECT table_name, ordinal_position, column_name, data_type, udt_name,
                                   character_maximum_length, numeric_precision, numeric_scale, is_nullable,
                                   column_default, is_identity, identity_generation, identity_start,
                                   identity_increment, is_generated, generation_expression
                            FROM information_schema.columns WHERE table_schema = %(s)s ORDER BY 1, 2"""),
            "constraints": q("""SELECT conrelid::regclass::text, conname, contype, pg_get_constraintdef(oid),
                                       condeferrable, condeferred
                                FROM pg_constraint WHERE connamespace = %(s)s::regnamespace ORDER BY 1, 2"""),
            "indexes": q("SELECT tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = %(s)s ORDER BY 1, 2"),
            "sequences": q("""SELECT sequencename, data_type::text, start_value, min_value, max_value, increment_by,
                                     cycle, cache_size FROM pg_sequences WHERE schemaname = %(s)s ORDER BY 1"""),
            "enums": q("""SELECT t.typname, array_agg(e.enumlabel ORDER BY e.enumsortorder)::text
                          FROM pg_type t JOIN pg_enum e ON e.enumtypid = t.oid
                          WHERE t.typnamespace = %(s)s::regnamespace GROUP BY 1 ORDER BY 1"""),
            # Phase 6b: which extensions exist, at which version, where (the whole database, not one schema)
            "extensions": q("""SELECT extname, extversion, extnamespace::regnamespace::text FROM pg_extension
                               WHERE %(s)s::text IS NOT NULL ORDER BY 1"""),
            # Phase 6c: the partition tree, as PostgreSQL itself prints keys and bounds
            "partitions": q("""SELECT c.relname, c.relkind::text, pg_get_partkeydef(c.oid), pg_get_expr(c.relpartbound, c.oid),
                                      (SELECT p.relname FROM pg_inherits i JOIN pg_class p ON p.oid = i.inhparent
                                        WHERE i.inhrelid = c.oid)
                               FROM pg_class c WHERE c.relnamespace = %(s)s::regnamespace
                                AND (c.relkind = 'p' OR c.relispartition) ORDER BY 1"""),
        }


def sequence_states(dsn: str, schema: str = "public") -> list[tuple]:
    """pg_sequences.last_value is NULL when nextval was never called."""
    with connect(dsn) as c:
        return [tuple(r) for r in c.execute(
            "SELECT sequencename, last_value FROM pg_sequences WHERE schemaname = %s ORDER BY 1", (schema,))]


def probe(dsn: str, statements: list[str]) -> list[tuple]:
    """Run each statement in its own savepoint inside ONE transaction that is
    rolled back at the end (only sequences advance; they never roll back).
    Returns, per statement, ('ok', rows) or ('error', SQLSTATE)."""
    out: list[tuple] = []
    with connect(dsn) as c, c.transaction(force_rollback=True):     # outer: always rolled back
        for s in statements:
            try:
                with c.transaction():                                 # inner: a savepoint per probe
                    cur = c.execute(s)
                    out.append(("ok", cur.fetchall() if cur.description else cur.rowcount))
            except psycopg.Error as exc:
                out.append(("error", exc.sqlstate))
    return out


def full_state(dsn: str) -> tuple:
    return data_fingerprint(dsn), schema_fingerprint(dsn), sequence_states(dsn)
