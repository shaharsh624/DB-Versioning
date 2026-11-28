"""Giving every row a permanent identity at commit time.

Rule (snapshot mode): a row whose primary key existed in the parent commit
is the SAME logical record; a primary key that is new gets a NEW record UUID;
a primary key that vanished is a deletion.

Known, unavoidable limits of snapshot-only observation (see context.md 4):
  * delete + re-insert of the same key between two commits looks like an
    update and cannot be detected;
  * a primary-key change looks like delete + insert.  We cannot know, but we
    WARN when the vanished and appeared rows have identical other values.
"""
from __future__ import annotations

import uuid as uuidlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from uuid import UUID

import psycopg
from psycopg import sql

from pgv.errors import DataIntegrityError, SchemaMismatchError, UnsupportedConstraintError
from pgv.identity.model import PK, Record, SeqState, Snapshot
from pgv.postgres.catalog import TableMeta, list_sequences, list_tables, load_table_meta
from pgv.postgres.connection import consistent_read, ensure_pinned
from pgv.postgres.serialization import capture_rows


@dataclass
class TableChanges:
    inserted: list[PK] = field(default_factory=list)
    deleted: list[PK] = field(default_factory=list)


@dataclass
class ReconcileReport:
    tables: dict[str, TableChanges] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def reconcile_table(meta: TableMeta, parent: dict[UUID, Record] | None,
                    rows: Iterable[tuple[str | None, ...]],
                    new_uuid: Callable[[], UUID]) -> tuple[dict[UUID, Record], TableChanges, list[str]]:
    names = [c.name for c in meta.columns]
    pk_idx = tuple(names.index(c) for c in meta.pk_columns)
    parent_by_pk = {r.pk: r for r in parent.values()} if parent else {}
    result: dict[UUID, Record] = {}
    changes = TableChanges()
    inserted: list[Record] = []
    seen: set[PK] = set()
    for values in rows:
        pk: PK = tuple(values[i] for i in pk_idx)  # type: ignore[misc]
        if pk in seen:
            raise DataIntegrityError(f"{meta.key}: duplicate primary key {pk} in capture")
        seen.add(pk)
        old = parent_by_pk.get(pk)
        if old is not None:
            rec = Record(old.uuid, pk, values)
        else:
            rec = Record(new_uuid(), pk, values)
            inserted.append(rec)
        result[rec.uuid] = rec
    deleted = [r for pk, r in parent_by_pk.items() if pk not in seen]
    changes.inserted = [r.pk for r in inserted]
    changes.deleted = [r.pk for r in deleted]

    warnings: list[str] = []
    non_key = [i for i in range(len(names)) if i not in pk_idx]
    if non_key and inserted and deleted:
        gone = {}
        for r in deleted:
            gone.setdefault(tuple(r.values[i] for i in non_key), []).append(r)
        for r in inserted:
            twins = gone.get(tuple(r.values[i] for i in non_key))
            if twins:
                warnings.append(
                    f"{meta.key}: key {twins[0].pk} disappeared and key {r.pk} appeared with "
                    f"identical other values; this may be a primary-key change. It is treated "
                    f"as a delete plus an insert with a NEW identity.")
    return result, changes, warnings


def _read_sequence(conn: psycopg.Connection, schema: str, name: str) -> SeqState:
    inc = conn.execute(
        "SELECT seqincrement FROM pg_sequence "
        "WHERE seqrelid = (quote_ident(%s) || '.' || quote_ident(%s))::regclass",
        (schema, name)).fetchone()[0]
    last, called = conn.execute(
        sql.SQL("SELECT last_value, is_called FROM {}").format(sql.Identifier(schema, name))).fetchone()
    return SeqState(int(last), bool(called), int(inc))


def capture_snapshot(conn: psycopg.Connection, schema: str = "public",
                     parent: Snapshot | None = None,
                     new_uuid: Callable[[], UUID] = uuidlib.uuid4) -> tuple[Snapshot, ReconcileReport]:
    """Capture one consistent state of `schema` and assign record identities
    by comparing with `parent` (None for the very first commit)."""
    report = ReconcileReport()
    with consistent_read(conn):
        ensure_pinned(conn)
        metas: dict[str, TableMeta] = {}
        for t in list_tables(conn, schema):
            m = load_table_meta(conn, schema, t)
            if not m.pk_columns:
                raise UnsupportedConstraintError(f"{m.key} has no primary key (not supported yet)")
            metas[m.key] = m
        if parent is not None and parent.meta != metas:
            raise SchemaMismatchError("schema differs from the parent commit; schema changes are not handled in E3")

        tables: dict[str, dict[UUID, Record]] = {}
        for key, m in metas.items():
            rows = capture_rows(conn, m.schema, m.name, m.columns)
            tables[key], changes, warns = reconcile_table(
                m, parent.tables[key] if parent else None, rows, new_uuid)
            report.tables[key] = changes
            report.warnings.extend(warns)

        # Sequences are read LAST.  They ignore the snapshot and show the live
        # value, which can only be >= any id used by the rows read above.
        wanted = set(list_sequences(conn, schema)) | {m.pk_sequence for m in metas.values() if m.pk_sequence}
        sequences = {f"{s}.{n}": _read_sequence(conn, s, n) for s, n in sorted(wanted)}
    return Snapshot(metas, tables, sequences), report
