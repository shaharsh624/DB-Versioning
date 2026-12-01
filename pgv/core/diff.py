"""Data diff by RECORD IDENTITY between two database states (decision 25).

A "side" is a commit, or a working database captured on the fly.  For each
table present on both sides:

  1. Chunks with the same object hash on both sides hold identical rows and are
     skipped WITHOUT being read.  Only chunks that differ are decoded, so the
     work is proportional to what changed, not to the table size.
  2. If both sides use the same key-range width (the normal case: the width is
     fixed when a table is first committed and inherited by every branch), the
     differing chunks are compared range by range, holding one pair at a time.
     Otherwise all differing chunks of the table are compared together.
  3. Rows are matched by record UUID, never by key value:
       only on the old side  -> removed      only on the new side -> added
       on both, other text   -> changed (with the column names that changed)
       on both, other key    -> key changed (possible after a Phase 3 merge)
     and separately: the same key held by two DIFFERENT records -> "shared key".
     Between two branches that is exactly the collision a merge must renumber.

Columns are compared by NAME, so after a schema change only the columns both
sides have are compared (added/removed columns belong to the schema diff).
Values are compared as PostgreSQL prints them: 1.0 -> 1.00 counts as a change.

Memory holds the changed rows (they are the report).  Above `limit` rows the
diff stops with DiffTooLargeError; `stat=True` keeps only counts and identities
and has no limit.
"""
from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from uuid import UUID

import psycopg

from pgv.core.chunks import decode_chunk
from pgv.core.manifest import ChunkRef, Manifest, SequenceState, TableEntry
from pgv.core.restorer import load_commit
from pgv.core.schema_diff import SchemaChange, schema_diff
from pgv.core.snapshotter import snapshot
from pgv.errors import DataIntegrityError, DiffTooLargeError
from pgv.postgres.rawcopy import parse_line
from pgv.postgres.schema import Schema
from pgv.storage.local import LocalObjectStore
from pgv.storage.object_store import ObjectKind, ObjectStore, PutResult, object_hash

DEFAULT_DIFF_ROW_LIMIT = 1_000_000

Value = str | None


@dataclass(frozen=True)
class Side:
    label: str                   # commit id, or "working database"
    manifest: Manifest
    schema: Schema
    store: ObjectStore


@dataclass(frozen=True)
class Row:
    uuid: UUID
    key: int | bytes                     # int keys, or the canonical key text (uuid / hash keys)
    values: dict[str, Value] | None      # None in stat mode


@dataclass(frozen=True)
class RowChange:
    uuid: UUID
    old_key: int
    new_key: int
    columns: tuple[tuple[str, Value, Value], ...]    # (column, old, new); empty in stat mode


@dataclass
class TableDiff:
    removed: list[Row] = field(default_factory=list)
    added: list[Row] = field(default_factory=list)
    changed: list[RowChange] = field(default_factory=list)
    key_changed: list[RowChange] = field(default_factory=list)
    shared_keys: list[tuple[int, UUID, UUID]] = field(default_factory=list)   # (key, old record, new record)
    chunks_read: int = 0
    chunks_skipped: int = 0

    @property
    def empty(self) -> bool:
        return not (self.removed or self.added or self.changed or self.key_changed)


@dataclass
class Diff:
    old: str
    new: str
    schema: list[SchemaChange] = field(default_factory=list)
    tables: dict[str, TableDiff] = field(default_factory=dict)            # only tables with row changes
    tables_added: dict[str, int] = field(default_factory=dict)            # name -> rows
    tables_removed: dict[str, int] = field(default_factory=dict)
    sequences: dict[str, tuple[SequenceState | None, SequenceState | None]] = field(default_factory=dict)

    @property
    def identical(self) -> bool:
        return not (self.schema or self.tables or self.tables_added or self.tables_removed or self.sequences)


def _key_text(k) -> str:
    return k.decode("utf-8", "replace").replace("\t", ", ") if isinstance(k, bytes) else str(k)


def diff_to_json(d: "Diff", view_data: bool = True) -> dict:
    """A Diff as JSON (`pgv --json diff`, the server's API).  Without `view_data`, rows appear by record
    identity and changed column names only: never a value or a key (decision 64)."""
    def row(r):
        out = {"record": str(r.uuid)}
        if view_data:
            out.update(key=_key_text(r.key), values=r.values)
        return out

    def change(c):
        out = {"record": str(c.uuid), "columns": [col for col, _, _ in c.columns]}
        if view_data:
            out.update(old_key=_key_text(c.old_key), new_key=_key_text(c.new_key),
                       values={col: {"old": o, "new": n} for col, o, n in c.columns})
        return out
    tables = {}
    for name, t in d.tables.items():
        tables[name] = {"added": [row(r) for r in t.added], "removed": [row(r) for r in t.removed],
                        "changed": [change(c) for c in t.changed], "key_changed": [change(c) for c in t.key_changed],
                        "counts": {"added": len(t.added), "removed": len(t.removed), "changed": len(t.changed),
                                   "key_changed": len(t.key_changed)}}
    return {"old": d.old, "new": d.new, "view_data": view_data,
            "schema": [{"what": c.what, "name": c.name, "change": c.change, "detail": c.detail} for c in d.schema],
            "tables": tables, "tables_added": d.tables_added, "tables_removed": d.tables_removed,
            "sequences": {n: [None if s is None else s.last_value for s in pair] for n, pair in d.sequences.items()}}


def commit_side(store: ObjectStore, commit_hash: str) -> Side:
    loaded = load_commit(store, commit_hash)
    return Side(commit_hash, loaded.manifest, loaded.schema, store)


class OverlayStore:
    """Reads from `base`; new objects go to `temp` only.  Lets a working
    database be captured for a diff without writing to the repository."""

    def __init__(self, base: ObjectStore, temp: ObjectStore) -> None:
        self.base, self.temp = base, temp

    def put(self, kind: ObjectKind, payload: bytes) -> PutResult:
        h = object_hash(ObjectKind(kind), payload)
        if self.base.exists(h):
            return PutResult(h, False, 0)
        return self.temp.put(kind, payload)

    def get(self, hash: str, kind: ObjectKind) -> bytes:
        return self.temp.get(hash, kind) if self.temp.exists(hash) else self.base.get(hash, kind)

    def exists(self, hash: str) -> bool:
        return self.temp.exists(hash) or self.base.exists(hash)


@contextmanager
def working_side(conn: psycopg.Connection, store: ObjectStore, schema: str,
                 parent: Manifest | None, chosen_keys: dict | None = None) -> Iterator[Side]:
    """Capture the database behind `conn` into a temporary store (deleted on exit)."""
    with tempfile.TemporaryDirectory(prefix="pgv-diff-") as tmp:
        overlay = OverlayStore(store, LocalObjectStore(tmp))
        snap = snapshot(conn, overlay, schema, parent, chosen_keys=chosen_keys)
        yield Side("working database", snap.manifest, snap.schema, overlay)


def diff(old: Side, new: Side, *, tables: set[str] | None = None, limit: int = DEFAULT_DIFF_ROW_LIMIT,
         stat: bool = False, include_schema: bool = True, include_data: bool = True) -> Diff:
    """Differences from `old` to `new`.  `tables` limits the data part to these
    qualified names ("public.staff")."""
    result = Diff(old.label, new.label)
    if include_schema:
        result.schema = schema_diff(old.schema, new.schema)
    if not include_data:
        return result
    a, b = old.manifest.tables, new.manifest.tables
    wanted = (set(a) | set(b)) if tables is None else tables
    result.tables_removed = {t: a[t].rows for t in sorted(set(a) - set(b)) if t in wanted}
    result.tables_added = {t: b[t].rows for t in sorted(set(b) - set(a)) if t in wanted}
    budget = [limit]
    for t in sorted(set(a) & set(b) & wanted):
        td = _table_diff(t, a[t], b[t], old.store, new.store, stat, budget)
        if not td.empty:
            result.tables[t] = td
    sa, sb = old.manifest.sequences, new.manifest.sequences
    result.sequences = {n: (sa.get(n), sb.get(n)) for n in sorted(set(sa) | set(sb)) if sa.get(n) != sb.get(n)}
    return result


def _groups(ea: TableEntry, eb: TableEntry, da: list[ChunkRef], db: list[ChunkRef]):
    if ea.width is not None and ea.width == eb.width and ea.key_kind == eb.key_kind and ea.pk == eb.pk:
        by_a = {c.bucket: c for c in da}
        by_b = {c.bucket: c for c in db}
        for bucket in sorted(set(by_a) | set(by_b)):
            yield [by_a[bucket]] if bucket in by_a else [], [by_b[bucket]] if bucket in by_b else []
    else:
        yield da, db


def _rows(refs: list[ChunkRef], store: ObjectStore, table: str) -> dict[UUID, tuple[int, bytes]]:
    out: dict[UUID, tuple[int, bytes]] = {}
    for ref in refs:
        chunk = decode_chunk(store.get(ref.hash, ObjectKind.CHUNK))
        for u, k, line in zip(chunk.uuids, chunk.keys, chunk.lines()):
            if u in out:
                raise DataIntegrityError(f"{table}: record {u} appears twice in one state")
            out[u] = (k, line)
    return out


def _table_diff(table: str, ea: TableEntry, eb: TableEntry, store_a: ObjectStore, store_b: ObjectStore,
                stat: bool, budget: list[int]) -> TableDiff:
    td = TableDiff()
    common = [c for c in ea.columns if c in eb.columns]
    same_columns = ea.columns == eb.columns
    ha, hb = {c.hash for c in ea.chunks}, {c.hash for c in eb.chunks}
    da = [c for c in ea.chunks if c.hash not in hb]
    db = [c for c in eb.chunks if c.hash not in ha]
    td.chunks_skipped = sum(1 for c in ea.chunks if c.hash in hb)
    td.chunks_read = len(da) + len(db)

    def values(line: bytes, columns: tuple[str, ...]) -> dict[str, Value]:
        return dict(zip(columns, parse_line(line)))

    def compare(u: UUID, ka: int, la: bytes, kb: int, lb: bytes) -> RowChange | None:
        if la == lb and ka == kb:
            return None
        if stat and same_columns:
            return RowChange(u, ka, kb, ()) if (la != lb or ka != kb) else None
        va, vb = values(la, ea.columns), values(lb, eb.columns)
        cols = tuple((c, va[c], vb[c]) for c in common if va[c] != vb[c])
        if not cols and ka == kb:
            return None                       # differs only in columns one side does not have
        return RowChange(u, ka, kb, () if stat else cols)

    def keep() -> None:
        if not stat:
            budget[0] -= 1
            if budget[0] < 0:
                raise DiffTooLargeError(f"diff holds more changed rows than the limit; use the row-count "
                                        f"summary (stat) or raise the limit (stopped at table {table})")

    pending_a: dict[UUID, tuple[int, bytes]] = {}
    pending_b: dict[UUID, tuple[int, bytes]] = {}
    for refs_a, refs_b in _groups(ea, eb, da, db):
        ra, rb = _rows(refs_a, store_a, table), _rows(refs_b, store_b, table)
        for u in ra.keys() & rb.keys():
            ch = compare(u, *ra[u], *rb[u])
            if ch is not None:
                td.changed.append(ch)
                keep()
        for side, rows, other in ((pending_a, ra, rb), (pending_b, rb, ra)):
            for u, kl in rows.items():
                if u not in other:
                    if u in side:
                        raise DataIntegrityError(f"{table}: record {u} appears twice in one state")
                    side[u] = kl
                    keep()
    for u in pending_a.keys() & pending_b.keys():       # moved to another key range: key changed
        (ka, la), (kb, lb) = pending_a.pop(u), pending_b.pop(u)
        ch = compare(u, ka, la, kb, lb)
        td.key_changed.append(ch if ch is not None else RowChange(u, ka, kb, ()))
    td.removed = [Row(u, k, None if stat else values(l, ea.columns))
                  for u, (k, l) in sorted(pending_a.items(), key=lambda kv: kv[1][0])]
    td.added = [Row(u, k, None if stat else values(l, eb.columns))
                for u, (k, l) in sorted(pending_b.items(), key=lambda kv: kv[1][0])]
    td.changed.sort(key=lambda c: c.new_key)
    td.key_changed.sort(key=lambda c: c.new_key)
    removed_by_key = {r.key: r.uuid for r in td.removed}
    td.shared_keys = [(r.key, removed_by_key[r.key], r.uuid) for r in td.added if r.key in removed_by_key]
    return td
