"""Capturing one consistent database state into chunks (commit step 1 + 2).

Everything happens inside ONE read-only REPEATABLE READ transaction.  In that
mode PostgreSQL gives the transaction a frozen picture ("snapshot") of the
database taken at its first query: rows committed by others afterwards are
invisible, so the schema and every table are read as of the same instant.

Per table:
  1. `COPY (SELECT cols FROM t ORDER BY pk) TO STDOUT` streams one text line
     per row in key order.  Nothing is collected for the whole table.
  2. Lines are grouped by key range ("bucket" = key // width).  When the
     bucket changes, the finished bucket becomes one chunk and is written to
     the object store, so memory holds at most ONE bucket (decision 16).
  3. Identity: the parent commit's chunk for the same bucket says which record
     UUID each key had.  A key found there keeps its UUID; a new key gets a new
     random UUID; a parent key that is gone is a deletion.
  4. If a bucket is byte-for-byte what the parent had, the parent's chunk is
     reused without writing anything (that is the deduplication).

Sequences are read LAST.  They are not part of the snapshot (nextval() is never
rolled back, so PostgreSQL shows their live value), which means the value read
can only be ahead of the rows read before it, never behind: safe.

Known limits (snapshot mode, see context.md section 4):
  * delete + re-insert of the same key between two commits looks like an
    update of one record: undetectable without triggers or WAL;
  * a primary-key change looks like delete + insert.  A WARNING is raised when
    a vanished and an appeared row have identical non-key values (a heuristic,
    not a guarantee, decision 6).
  * the first commit of a table runs one extra full scan to size its chunks.
  * a long capture holds a snapshot open, which delays VACUUM on the source.
"""
from __future__ import annotations

import hashlib
import time
import uuid as uuidlib
from collections.abc import Callable
from dataclasses import dataclass, field
from uuid import UUID

import psycopg
from psycopg import sql

from pgv.core.chunks import Chunk, LineDigest, choose_width, decode_chunk, encode_chunk
from pgv.core.manifest import ChunkRef, Manifest, SequenceState, TableEntry
from pgv.errors import ChunkTooLargeError, DataIntegrityError
from pgv.postgres.connection import consistent_read, ensure_pinned
from pgv.postgres.schema import Schema, Table, capture_schema, encode_schema
from pgv.storage.object_store import ObjectKind, ObjectStore

DEFAULT_MAX_CHUNK_BYTES = 64 * 1024 * 1024
SLOW_CAPTURE_SECONDS = 600.0
PK_CHANGE_CHECK_LIMIT = 100_000      # rows per side remembered for the PK-change heuristic


@dataclass
class TableStats:
    rows: int = 0
    inserted: int = 0
    updated: int = 0          # same key as in the parent, different line
    deleted: int = 0
    chunks: int = 0
    chunks_written: int = 0


@dataclass
class SnapshotResult:
    manifest: Manifest
    schema: Schema
    schema_hash: str
    warnings: list[str] = field(default_factory=list)
    tables: dict[str, TableStats] = field(default_factory=dict)
    objects_written: int = 0
    bytes_written: int = 0


class _PkChangeDetector:
    """Remembers a short fingerprint of the non-key values of deleted and of
    inserted rows; a fingerprint on both sides suggests a changed key."""

    def __init__(self, table: str, pk_index: int) -> None:
        self.table, self.pk_index = table, pk_index
        self.deleted: dict[bytes, int] = {}
        self.inserted: dict[bytes, int] = {}
        self.overflow = False

    def _fp(self, line: bytes) -> bytes:
        fields = line.rstrip(b"\n").split(b"\t")
        del fields[self.pk_index]
        return hashlib.blake2b(b"\t".join(fields), digest_size=16).digest()

    def note(self, side: dict[bytes, int], key: int, line: bytes) -> None:
        if self.overflow:
            return
        if len(side) >= PK_CHANGE_CHECK_LIMIT:
            self.overflow = True
            return
        side.setdefault(self._fp(line), key)

    def warnings(self) -> list[str]:
        if self.overflow:
            return [f"{self.table}: more than {PK_CHANGE_CHECK_LIMIT} rows inserted or deleted; the "
                    f"primary-key-change check was skipped for this commit"]
        out = []
        for fp, new_key in sorted(self.inserted.items(), key=lambda kv: kv[1]):
            old_key = self.deleted.get(fp)
            if old_key is not None:
                out.append(f"{self.table}: key {old_key} disappeared and key {new_key} appeared with identical "
                           f"other values; this may be a primary-key change. It is recorded as a delete plus "
                           f"an insert with a NEW identity.")
        return out


def snapshot(conn: psycopg.Connection, store: ObjectStore, schema: str = "public",
             parent: Manifest | None = None, *, new_uuid: Callable[[], UUID] = uuidlib.uuid4,
             max_chunk_bytes: int = DEFAULT_MAX_CHUNK_BYTES,
             identity_hints: dict[str, dict[int, UUID]] | None = None,
             progress: Callable[[str, int], None] | None = None, timeout: str | None = None,
             slow_after: float = SLOW_CAPTURE_SECONDS) -> SnapshotResult:
    """Capture `schema` into `store`.  Writes chunk and schema objects only;
    the caller writes the manifest/commit and publishes (see repository.py).

    `identity_hints` (used by merge): table -> key -> record UUID for rows the
    parent does not have.  When given, it is STRICT: a new key without a hint
    is an error, because a merge result must keep exactly the merged identities.

    Long captures (decision 40): `progress(table, rows_so_far)` is called as
    chunks are cut; `timeout` (e.g. "30min") cancels the capture after that
    long; a capture that held its snapshot longer than `slow_after` seconds
    adds a warning, because an open snapshot delays VACUUM on the source.
    Cancelling (timeout, Ctrl-C, pg_cancel_backend) rolls back the read-only
    transaction; objects already written are left for garbage collection."""
    ensure_pinned(conn)
    started = time.monotonic()
    with consistent_read(conn):
        if timeout:
            conn.execute("SELECT set_config('statement_timeout', %s, true)", (timeout,))
        cap = capture_schema(conn, schema)
        put = store.put(ObjectKind.SCHEMA, encode_schema(cap.schema))
        result = SnapshotResult(Manifest(put.hash), cap.schema, put.hash, list(cap.warnings))
        _count(result, put)
        tables: dict[str, TableEntry] = {}
        for name, table in cap.schema.tables.items():
            key = cap.schema.qualified(name)
            prev = parent.tables.get(key) if parent else None
            hints = identity_hints.get(key, {}) if identity_hints is not None else None
            tables[key], stats, warns = _snapshot_table(conn, store, cap.schema, table, prev, new_uuid,
                                                        max_chunk_bytes, result, hints, progress)
            result.tables[key] = stats
            result.warnings.extend(warns)
        # LAST: sequences show live values, which are >= anything used by the rows read above
        sequences = {cap.schema.qualified(n): _read_sequence(conn, schema, n) for n in cap.schema.sequences}
    result.manifest = Manifest(put.hash, tables, sequences)
    elapsed = time.monotonic() - started
    if elapsed > slow_after:
        result.warnings.append(f"the capture held one snapshot open for {elapsed / 60:.1f} minutes; while it is open "
                               f"PostgreSQL cannot VACUUM newer row versions on the source database")
    return result


def _count(result: SnapshotResult, put) -> None:
    if put.created:
        result.objects_written += 1
        result.bytes_written += put.stored_bytes


def _read_sequence(conn: psycopg.Connection, schema: str, name: str) -> SequenceState:
    last, called = conn.execute(sql.SQL("SELECT last_value, is_called FROM {}").format(
        sql.Identifier(schema, name))).fetchone()
    return SequenceState(int(last), bool(called))


def _snapshot_table(conn, store: ObjectStore, schema: Schema, table: Table, prev: TableEntry | None,
                    new_uuid: Callable[[], UUID], max_chunk_bytes: int, result: SnapshotResult,
                    hints: dict[int, UUID] | None = None, progress: Callable[[str, int], None] | None = None):
    qname = schema.qualified(table.name)
    cols = [c.name for c in table.columns]
    pk_index = cols.index(table.pk)
    ident = sql.Identifier(schema.name, table.name)
    pk = sql.Identifier(table.pk)

    # A parent table with the same key column carries over its width and identities.
    same_table = prev is not None and prev.pk == table.pk
    width = prev.width if same_table and prev.width else None
    if width is None:
        n, lo, hi, nbytes = conn.execute(sql.SQL(
            "SELECT count(*), min({pk}), max({pk}), coalesce(sum(octet_length(t::text)), 0) FROM {t} t"
        ).format(pk=pk, t=ident)).fetchone()
        width = choose_width(int(n), max(int(nbytes), int(n)), int(lo), int(hi)) if n else None
    parent_chunks = {c.bucket: c for c in prev.chunks} if same_table else {}

    stats = TableStats()
    digest = LineDigest()
    detector = _PkChangeDetector(qname, pk_index)
    refs: list[ChunkRef] = []
    seen_buckets: set[int] = set()

    def flush(bucket: int, keys: list[int], lines: list[bytes]) -> None:
        old_ref = parent_chunks.get(bucket)
        old_blob, old_ids, old_lines = b"", {}, {}
        if old_ref is not None:
            old_blob = store.get(old_ref.hash, ObjectKind.CHUNK)      # verified by hash on read
            old = decode_chunk(old_blob)
            old_ids = dict(zip(old.keys, old.uuids))
            old_lines = dict(zip(old.keys, old.lines()))
        uuids = []
        for k, line in zip(keys, lines):
            u = old_ids.get(k)
            if u is None:
                if hints is None:
                    u = new_uuid()
                elif k in hints:
                    u = hints[k]
                else:
                    raise DataIntegrityError(f"{qname}: a row with no known record identity appeared while "
                                             f"capturing a merge result (internal error); nothing was published")
                stats.inserted += 1
                detector.note(detector.inserted, k, line)
            elif old_lines[k] != line:
                stats.updated += 1
            uuids.append(u)
        current = set(keys)
        for k, line in old_lines.items():
            if k not in current:
                stats.deleted += 1
                detector.note(detector.deleted, k, line)
        chunk = Chunk(tuple(uuids), tuple(keys), b"".join(lines))
        blob = encode_chunk(chunk)
        if old_ref is not None and blob == old_blob:
            h = old_ref.hash                                         # unchanged: reuse, write nothing
            touch = getattr(store, "touch", None)
            if touch is not None:
                touch(h)                                             # ... but mark it as used (GC grace)
        else:
            p = store.put(ObjectKind.CHUNK, blob)
            h = p.hash
            if p.created:
                stats.chunks_written += 1
            _count(result, p)
        refs.append(ChunkRef(bucket, h, chunk.rows))
        digest.update(chunk.data, chunk.rows)
        stats.rows += chunk.rows
        stats.chunks += 1
        seen_buckets.add(bucket)
        if progress is not None:
            progress(qname, stats.rows)

    if width is not None:
        query = sql.SQL("COPY (SELECT {cols} FROM {t} ORDER BY {pk}) TO STDOUT").format(
            cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols), t=ident, pk=pk)
        bucket: int | None = None
        keys: list[int] = []
        lines: list[bytes] = []
        size = 0
        with conn.cursor() as cur, cur.copy(query) as copy:
            for message in copy:
                line = bytes(message)
                try:
                    key = int(line.split(b"\t", pk_index + 1)[pk_index])
                except (ValueError, IndexError):
                    raise DataIntegrityError(f"{qname}: could not read the integer key of a row") from None
                b = key // width
                if b != bucket:
                    if keys:
                        flush(bucket, keys, lines)  # type: ignore[arg-type]
                    bucket, keys, lines, size = b, [], [], 0
                keys.append(key)
                lines.append(line)
                size += len(line)
                if size > max_chunk_bytes:
                    raise ChunkTooLargeError(
                        f"{qname}: key range {bucket * width}..{bucket * width + width - 1} holds more than "
                        f"{max_chunk_bytes} bytes. The table's chunk width ({width} keys) was fixed at its first "
                        f"commit and the keys have since become much denser. Raise the chunk-size limit; "
                        f"re-chunking a table is not supported yet.")
        if keys:
            flush(bucket, keys, lines)  # type: ignore[arg-type]

    # Parent buckets that now hold no rows at all: every row in them was deleted.
    for b, ref in parent_chunks.items():
        if b not in seen_buckets:
            old = decode_chunk(store.get(ref.hash, ObjectKind.CHUNK))
            for k, line in zip(old.keys, old.lines()):
                stats.deleted += 1
                detector.note(detector.deleted, k, line)

    entry = TableEntry(table.pk, tuple(cols), width, stats.rows, digest.hexdigest(), tuple(refs))
    return entry, stats, detector.warnings()
