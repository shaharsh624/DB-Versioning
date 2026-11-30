"""`status`: what would a commit change, without writing anything?

It runs the real snapshotter (same consistent read, same identity rules, same
chunking), but hands it a READ-ONLY view of the object store: `put` only
computes the object's name and reports whether it is already stored, and
never writes.  So status and commit can never disagree about what changed,
and status leaves no trace in the repository.

Cost: a status reads the whole database, exactly like a commit (snapshot mode
has no cheaper way to know what changed).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import psycopg

from pgv.core.manifest import Manifest
from pgv.core.snapshotter import DEFAULT_MAX_CHUNK_BYTES, TableStats, snapshot
from pgv.storage.object_store import ObjectKind, ObjectStore, PutResult, object_hash


class ReadOnlyStore:
    """An ObjectStore view that reads from `inner` and never writes to it."""

    def __init__(self, inner: ObjectStore) -> None:
        self.inner = inner

    def put(self, kind: ObjectKind, payload: bytes) -> PutResult:
        h = object_hash(ObjectKind(kind), payload)
        return PutResult(h, not self.inner.exists(h), 0)

    def get(self, hash: str, kind: ObjectKind) -> bytes:
        return self.inner.get(hash, kind)

    def exists(self, hash: str) -> bool:
        return self.inner.exists(hash)


@dataclass
class StatusReport:
    head: str | None
    schema_changed: bool = False
    tables_added: list[str] = field(default_factory=list)
    tables_removed: list[str] = field(default_factory=list)
    tables: dict[str, TableStats] = field(default_factory=dict)     # only tables with row changes
    sequences_changed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not (self.schema_changed or self.tables_added or self.tables_removed or self.tables
                    or self.sequences_changed)


def status(conn: psycopg.Connection, store: ObjectStore, schema: str, head: str | None,
           parent: Manifest | None, *, max_chunk_bytes: int = DEFAULT_MAX_CHUNK_BYTES,
           chosen_keys: dict | None = None) -> StatusReport:
    snap = snapshot(conn, ReadOnlyStore(store), schema, parent, max_chunk_bytes=max_chunk_bytes,
                    chosen_keys=chosen_keys)
    m = snap.manifest
    report = StatusReport(head, warnings=snap.warnings)
    old_tables = parent.tables if parent else {}
    old_seqs = parent.sequences if parent else {}
    report.schema_changed = parent is None or m.schema != parent.schema
    report.tables_added = sorted(set(m.tables) - set(old_tables))
    report.tables_removed = sorted(set(old_tables) - set(m.tables))
    report.tables = {t: s for t, s in sorted(snap.tables.items()) if s.inserted or s.updated or s.deleted}
    report.sequences_changed = sorted(n for n, s in m.sequences.items() if old_seqs.get(n) != s)
    return report
