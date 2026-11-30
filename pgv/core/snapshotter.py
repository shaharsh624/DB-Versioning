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
from pgv.core.keys import KeySpec, choose_bits, uuid_number
from pgv.core import tracking
from pgv.core.manifest import ChunkRef, Manifest, SequenceState, TableEntry
from pgv.errors import ChunkTooLargeError, DataIntegrityError, UnsupportedSchemaError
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
    reused_unread: int = 0    # chunks reused without opening them (same row digest as the parent's)


@dataclass
class SnapshotResult:
    manifest: Manifest
    schema: Schema
    schema_hash: str
    warnings: list[str] = field(default_factory=list)
    tables: dict[str, TableStats] = field(default_factory=dict)
    objects_written: int = 0
    bytes_written: int = 0
    track_log: "tracking.TrackLog | None" = None      # read in the capture snapshot; cleared after publish


class _PkChangeDetector:
    """Remembers a short fingerprint of the non-key values of deleted and of
    inserted rows; a fingerprint on both sides suggests a changed key."""

    def __init__(self, table: str, key_idx: tuple[int, ...], display) -> None:
        self.table, self.key_idx, self.display = table, key_idx, display
        self.deleted: dict[bytes, int] = {}
        self.inserted: dict[bytes, int] = {}
        self.overflow = False

    def _fp(self, line: bytes) -> bytes:
        fields = line.rstrip(b"\n").split(b"\t")
        for i in sorted(self.key_idx, reverse=True):
            del fields[i]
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
                out.append(f"{self.table}: key {self.display(old_key)} disappeared and key {self.display(new_key)} appeared with identical "
                           f"other values; this may be a primary-key change. It is recorded as a delete plus "
                           f"an insert with a NEW identity.")
        return out


def snapshot(conn: psycopg.Connection, store: ObjectStore, schema: str = "public",
             parent: Manifest | None = None, *, new_uuid: Callable[[], UUID] = uuidlib.uuid4,
             max_chunk_bytes: int = DEFAULT_MAX_CHUNK_BYTES,
             identity_hints: dict[str, dict[int, UUID]] | None = None,
             progress: Callable[[str, int], None] | None = None, timeout: str | None = None,
             slow_after: float = SLOW_CAPTURE_SECONDS, parent_commit: str | None = None,
             chosen_keys: dict | None = None) -> SnapshotResult:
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
    transaction; objects already written are left for garbage collection.

    Identity tracking (decision 50): if the database has pgv_track, its log is read in this
    same snapshot and replayed per table (see tracking.py), but only when it is relative to
    `parent_commit`.  `result.track_log` is what the caller clears after publishing."""
    ensure_pinned(conn)
    started = time.monotonic()
    with consistent_read(conn):
        if timeout:
            conn.execute("SELECT set_config('statement_timeout', %s, true)", (timeout,))
        cap = capture_schema(conn, schema, chosen_keys=chosen_keys)
        put = store.put(ObjectKind.SCHEMA, encode_schema(cap.schema))
        result = SnapshotResult(Manifest(put.hash), cap.schema, put.hash, list(cap.warnings))
        _count(result, put)
        tlog = tracking.read_log(conn, schema)
        result.track_log = tlog
        use_log = tlog is not None and parent is not None and tlog.base_commit == parent_commit
        if tlog is not None and parent is not None and not use_log:
            result.warnings.append("the identity-tracking log is not relative to this commit's parent (an earlier "
                                   "clean-up was interrupted, or the database was changed outside pgv); identities "
                                   "were compared this time, and tracking starts again from this commit")
        tables: dict[str, TableEntry] = {}
        for name, table in cap.schema.tables.items():
            key = cap.schema.qualified(name)
            prev = parent.tables.get(key) if parent else None
            hints = identity_hints.get(key, {}) if identity_hints is not None else None
            tracked = None
            if use_log and prev is not None and prev.pk == table.pk and prev.key_kind == table.key_kind \
                    and table.key_kind != "uuid":           # a uuid key IS its identity: nothing to track
                if name not in tlog.triggered:              # type: ignore[union-attr]
                    result.warnings.append(f"table {name}: its tracking trigger is missing or disabled; "
                                           f"identities were compared")
                elif tlog.by_table.get(name):               # type: ignore[union-attr]
                    try:
                        tracked = _resolve(tracking.replay(tlog.by_table[name], table.key_kind), prev, store)
                    except tracking.Ambiguous as exc:
                        result.warnings.append(f"table {name}: the tracking log cannot be replayed without "
                                               f"guessing ({exc}); identities were compared")
            try:
                try:
                    tables[key], stats, warns = _snapshot_table(conn, store, cap.schema, table, prev, new_uuid,
                                                                max_chunk_bytes, result, hints, progress, tracked)
                except _TrackMismatch as exc:
                    result.warnings.append(f"table {name}: the tracking log disagrees with the data ({exc}); "
                                           f"identities were compared")
                    tables[key], stats, warns = _snapshot_table(conn, store, cap.schema, table, prev, new_uuid,
                                                                max_chunk_bytes, result, hints, progress)
            except psycopg.errors.InsufficientPrivilege as exc:
                if "row-level security" not in str(exc):
                    raise
                # row_security = off (pinned): PostgreSQL refuses instead of silently hiding rows
                raise UnsupportedSchemaError(cap.schema.name, [
                    f"table {name}: a row-level security policy applies to pgv's role (FORCE ROW LEVEL SECURITY, "
                    f"or the role is not the table's owner), so it could not read every row; connect as the "
                    f"owner without FORCE, or as a role with BYPASSRLS"]) from None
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


class _TrackMismatch(Exception):
    """The replayed tracking log does not match the rows actually read."""


_UNTOUCHED = object()


def _resolve(rp: "tracking.Replay", prev: TableEntry, store: ObjectStore) -> tuple[dict, bool]:
    """Replay origins -> record UUIDs: ("parent", k) becomes the parent's identity at key k."""
    spec, by_bucket = prev.key_spec(), {c.bucket: c for c in prev.chunks}
    decoded: dict[int, dict] = {}
    out: dict = {}
    for key, origin in rp.state.items():
        if isinstance(origin, tuple):
            b = spec.bucket(origin[1])
            if b not in decoded:
                ref = by_bucket.get(b)
                chunk = decode_chunk(store.get(ref.hash, ObjectKind.CHUNK)) if ref else None
                decoded[b] = dict(zip(chunk.keys, chunk.uuids)) if chunk else {}
            u = decoded[b].get(origin[1])
            if u is None:                            # moved FROM a key the parent never had
                raise tracking.Ambiguous("a key change from a key that did not exist")
            origin = u
        out[key] = origin
    return out, rp.truncated


def _snapshot_table(conn, store: ObjectStore, schema: Schema, table: Table, prev: TableEntry | None,
                    new_uuid: Callable[[], UUID], max_chunk_bytes: int, result: SnapshotResult,
                    hints: dict | None = None, progress: Callable[[str, int], None] | None = None,
                    tracked: tuple[dict, bool] | None = None):
    qname = schema.qualified(table.name)
    cols = [c.name for c in table.columns]
    kind = table.key_kind
    key_idx = tuple(cols.index(k) for k in table.pk)
    ident = sql.Identifier(schema.name, table.name)

    # A parent table with the same key (columns and kind) carries over its width/bits and identities.
    same_table = prev is not None and prev.pk == table.pk and prev.key_kind == kind
    width = prev.width if same_table and prev.width is not None else None
    if width is None:
        if kind == "int":
            pk = sql.Identifier(table.pk[0])
            n, lo, hi, nbytes = conn.execute(sql.SQL(
                "SELECT count(*), min({pk}), max({pk}), coalesce(sum(octet_length(t::text)), 0) FROM {t} t"
            ).format(pk=pk, t=ident)).fetchone()
            width = choose_width(int(n), max(int(nbytes), int(n)), int(lo), int(hi)) if n else None
        elif kind == "uuid":                 # ranges on the 128-bit value (no min/max aggregate for uuid)
            pk = sql.Identifier(table.pk[0])
            n, nbytes = conn.execute(sql.SQL(
                "SELECT count(*), coalesce(sum(octet_length(t::text)), 0) FROM {t} t").format(t=ident)).fetchone()
            width = None
            if n:
                lo = conn.execute(sql.SQL("SELECT {pk}::text FROM {t} ORDER BY {pk} LIMIT 1").format(
                    pk=pk, t=ident)).fetchone()[0]
                hi = conn.execute(sql.SQL("SELECT {pk}::text FROM {t} ORDER BY {pk} DESC LIMIT 1").format(
                    pk=pk, t=ident)).fetchone()[0]
                width = choose_width(int(n), max(int(nbytes), int(n)), uuid_number(lo.encode()),
                                     uuid_number(hi.encode()))
        else:
            n, nbytes = conn.execute(sql.SQL(
                "SELECT count(*), coalesce(sum(octet_length(t::text)), 0) FROM {t} t").format(t=ident)).fetchone()
            width = choose_bits(int(n), max(int(nbytes), int(n))) if n else None
    spec = KeySpec(kind, table.pk, width if width is not None else 0)
    parent_chunks = {c.bucket: c for c in prev.chunks} if same_table else {}

    stats = TableStats()
    digest = LineDigest()
    detector = _PkChangeDetector(qname, key_idx, spec.display)
    refs: list[ChunkRef] = []
    seen_buckets: set[int] = set()
    tstate, ttrunc = tracked if tracked is not None else ({}, False)
    tseen: set = set()
    # identities the log moved to another key: their old key's absence is not a deletion
    tmoved = {o for o in tstate.values() if isinstance(o, UUID)}

    def flush(bucket: int, keys: list, lines: list[bytes]) -> None:
        old_ref = parent_chunks.get(bucket)
        data = b"".join(lines)
        rows_digest = hashlib.sha256(data).hexdigest()
        if (old_ref is not None and old_ref.digest == rows_digest and old_ref.rows == len(lines)
                and hints is None and tracked is None):
            # The same rows as the parent's chunk, and nothing can give them another identity (no merge
            # hints, no tracking log for this table): the chunk would be byte-identical, so reuse it
            # WITHOUT opening it (decision 53; saves a read, a decompress, a hash and, on Windows, the
            # antivirus' first-read scan).
            touch = getattr(store, "touch", None)
            if touch is not None:
                touch(old_ref.hash)
            refs.append(ChunkRef(bucket, old_ref.hash, len(lines), rows_digest))
            digest.update(data, len(lines))
            stats.rows += len(lines)
            stats.chunks += 1
            stats.reused_unread += 1
            seen_buckets.add(bucket)
            if progress is not None:
                progress(qname, stats.rows)
            return
        old_blob, old_ids, old_lines = b"", {}, {}
        if old_ref is not None:
            old_blob = store.get(old_ref.hash, ObjectKind.CHUNK)      # verified by hash on read
            old = decode_chunk(old_blob)
            old_ids = dict(zip(old.keys, old.uuids))
            old_lines = dict(zip(old.keys, old.lines()))
        uuids = []
        for k, line in zip(keys, lines):
            u = old_ids.get(k)
            own = spec.record_uuid(k)                    # uuid keys: the key IS the identity
            if own is not None:
                if u is None:
                    stats.inserted += 1
                    detector.note(detector.inserted, k, line)
                elif old_lines[k] != line:
                    stats.updated += 1
                uuids.append(own)
                continue
            if tracked is not None:                     # the tracking log says where this record came from
                origin = tstate.get(k, _UNTOUCHED)
                if origin is _UNTOUCHED:
                    if ttrunc or u is None:              # appeared without any logged insert
                        raise _TrackMismatch(f"key {spec.display(k)} is not in the log")
                else:
                    tseen.add(k)
                    if origin is None:
                        raise _TrackMismatch(f"the log says key {spec.display(k)} holds no record")
                    if origin == tracking.NEW or origin != u:
                        u = new_uuid() if origin == tracking.NEW else origin
                        if origin == tracking.NEW:
                            stats.inserted += 1          # a delete + re-insert is a NEW record ...
                            if k in old_ids:
                                stats.deleted += 1       # ... and the old one is gone
                        else:
                            stats.updated += 1           # a key change keeps the record
                        uuids.append(u)
                        continue
            if hints is not None and k in hints and hints[k] != u:
                # the merge decided this key belongs to a DIFFERENT record than the parent's (prefer
                # theirs replaced ours' row, or the merge deleted ours' record and theirs reuses the key)
                u = None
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
            if k not in current and old_ids[k] not in tmoved:
                stats.deleted += 1
                detector.note(detector.deleted, k, line)
        chunk = Chunk(tuple(uuids), tuple(keys), data)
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
        refs.append(ChunkRef(bucket, h, chunk.rows, rows_digest))
        digest.update(chunk.data, chunk.rows)
        stats.rows += chunk.rows
        stats.chunks += 1
        seen_buckets.add(bucket)
        if progress is not None:
            progress(qname, stats.rows)

    if width is not None:
        query = spec.copy_query(ident, tuple(cols))
        bucket: int | None = None
        keys: list = []
        lines: list[bytes] = []
        size = 0
        with conn.cursor() as cur, cur.copy(query) as copy:
            for message in copy:
                b_sql, line = spec.split_line(bytes(message))
                try:
                    if kind == "int":
                        key = int(line.split(b"\t", key_idx[0] + 1)[key_idx[0]])
                    else:
                        key = spec.key_of(line[:-1].split(b"\t"), key_idx)
                except (ValueError, IndexError):
                    raise DataIntegrityError(f"{qname}: could not read the key of a row") from None
                b = spec.bucket(key)
                if b_sql is not None and b_sql != b:
                    raise DataIntegrityError(
                        f"{qname}: PostgreSQL and pgv computed different chunk buckets for a key ({b_sql} vs {b}); "
                        f"its text form is not what pgv expects. Nothing was published.")
                if b != bucket:
                    if keys:
                        flush(bucket, keys, lines)  # type: ignore[arg-type]
                    bucket, keys, lines, size = b, [], [], 0
                keys.append(key)
                lines.append(line)
                size += len(line)
                if size > max_chunk_bytes:
                    where = (f"key range {bucket * width}..{bucket * width + width - 1}" if kind == "int"
                             else f"bucket {bucket}")
                    raise ChunkTooLargeError(
                        f"{qname}: {where} holds more than {max_chunk_bytes} bytes. The table's chunking was "
                        f"fixed at its first commit and the table has since grown much denser. Raise the "
                        f"chunk-size limit; re-chunking a table is not supported yet.")
        if keys:
            flush(bucket, keys, lines)  # type: ignore[arg-type]

    # Parent buckets that now hold no rows at all: every row in them was deleted.
    for b, ref in parent_chunks.items():
        if b not in seen_buckets:
            old = decode_chunk(store.get(ref.hash, ObjectKind.CHUNK))
            for k, u, line in zip(old.keys, old.uuids, old.lines()):
                if u in tmoved:
                    continue
                stats.deleted += 1
                detector.note(detector.deleted, k, line)

    if tracked is not None:
        missing = [k for k, o in tstate.items() if o is not None and k not in tseen]
        if missing:
            raise _TrackMismatch(f"the log says key {spec.display(missing[0])} holds a record, but it is not there")
    entry = TableEntry(table.pk, tuple(cols), width, stats.rows, digest.hexdigest(), tuple(refs), kind)
    # with an exact log, "looks like a primary-key change" guesses are not needed
    return entry, stats, ([] if tracked is not None else detector.warnings())
