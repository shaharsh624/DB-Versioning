"""Manifest and commit objects.

MANIFEST: the complete description of one database state.  It names the schema
object and, for every table, every chunk (bucket number, object hash, rows),
plus every sequence's exact state.  Nothing else is needed to rebuild the
database: no parent commit, no metadata database (plan 5.2: "the manifest is
authoritative").

COMMIT: who/when/why, the parent commit(s), the manifest hash and the
PostgreSQL major version that produced the COPY text (decision 17).  The
commit's object hash IS the commit id.

Both are stored as *canonical JSON*: keys sorted, no spaces, ASCII only,
integers only (no floats, whose text form is ambiguous).  Canonical means the
same content always gives the same bytes, hence the same hash; that is how an
unchanged database is recognised ("nothing to commit") and how unchanged
manifests are shared.  Decoding is strict: unknown or missing fields, wrong
types, duplicate keys and non-canonical bytes are all refused, so a damaged or
hand-edited object can never be half-understood.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from pgv.core.canonical import (
    canonical_json, parse_canonical, req_hash, req_int, req_str, require_fields,
)
from pgv.errors import ManifestFormatError

MANIFEST_FORMAT = "pgv-manifest/1"
COMMIT_FORMAT = "pgv-commit/1"
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


# -- manifest -------------------------------------------------------------------

@dataclass(frozen=True)
class ChunkRef:
    bucket: int
    hash: str
    rows: int


@dataclass(frozen=True)
class TableEntry:
    pk: str                          # the single integer primary-key column
    columns: tuple[str, ...]         # COPY column order
    width: int | None                # key-range width; None until the table first has rows
    rows: int
    digest: str                      # SHA-256 of all COPY lines in key order
    chunks: tuple[ChunkRef, ...]

    def __post_init__(self) -> None:
        if not self.columns or len(set(self.columns)) != len(self.columns):
            raise ManifestFormatError(f"columns must be non-empty and unique: {self.columns}")
        if self.pk not in self.columns:
            raise ManifestFormatError(f"primary key {self.pk!r} is not one of the columns")
        req_hash(self.digest, "table digest")
        req_int(self.rows, "table rows", 0)
        if self.width is None:
            if self.rows or self.chunks:
                raise ManifestFormatError("a table with rows must have a key-range width")
        else:
            req_int(self.width, "width", 1)
        prev = None
        for c in self.chunks:
            req_int(c.bucket, "bucket")
            req_hash(c.hash, "chunk hash")
            req_int(c.rows, "chunk rows", 1)
            if prev is not None and c.bucket <= prev:
                raise ManifestFormatError(f"chunk buckets not strictly increasing ({prev} then {c.bucket})")
            prev = c.bucket
        if sum(c.rows for c in self.chunks) != self.rows:
            raise ManifestFormatError(f"chunk rows add up to {sum(c.rows for c in self.chunks)}, table says {self.rows}")


@dataclass(frozen=True)
class SequenceState:
    last_value: int
    is_called: bool


@dataclass(frozen=True)
class Manifest:
    schema: str                                   # hash of the schema object
    tables: dict[str, TableEntry] = field(default_factory=dict)
    sequences: dict[str, SequenceState] = field(default_factory=dict)

    def __post_init__(self) -> None:
        req_hash(self.schema, "schema hash")
        for s in self.sequences.values():
            req_int(s.last_value, "sequence last_value")
            if type(s.is_called) is not bool:
                raise ManifestFormatError("sequence is_called must be true/false")

    def chunk_hashes(self) -> set[str]:
        return {c.hash for t in self.tables.values() for c in t.chunks}

    def referenced_objects(self) -> set[str]:
        return {self.schema} | self.chunk_hashes()


def encode_manifest(m: Manifest) -> bytes:
    return canonical_json({
        "format": MANIFEST_FORMAT,
        "schema": m.schema,
        "tables": {name: {"pk": t.pk, "columns": list(t.columns), "width": t.width, "rows": t.rows,
                          "digest": t.digest, "chunks": [[c.bucket, c.hash, c.rows] for c in t.chunks]}
                   for name, t in m.tables.items()},
        "sequences": {name: [s.last_value, s.is_called] for name, s in m.sequences.items()},
    })


def decode_manifest(blob: bytes) -> Manifest:
    d = parse_canonical(blob, "manifest")
    require_fields(d, {"format", "schema", "tables", "sequences"}, "manifest")
    if d["format"] != MANIFEST_FORMAT:
        raise ManifestFormatError(f"unsupported manifest format {d['format']!r} (this pgv reads {MANIFEST_FORMAT})")
    if not isinstance(d["tables"], dict) or not isinstance(d["sequences"], dict):
        raise ManifestFormatError("manifest tables/sequences must be objects")
    tables: dict[str, TableEntry] = {}
    for name, t in d["tables"].items():
        if not isinstance(t, dict):
            raise ManifestFormatError(f"table {name!r} must be an object")
        require_fields(t, {"pk", "columns", "width", "rows", "digest", "chunks"}, f"table {name!r}")
        if not isinstance(t["columns"], list) or not isinstance(t["chunks"], list):
            raise ManifestFormatError(f"table {name!r}: columns and chunks must be lists")
        chunks = []
        for c in t["chunks"]:
            if not (isinstance(c, list) and len(c) == 3):
                raise ManifestFormatError(f"table {name!r}: chunk entry {c!r} must be [bucket, hash, rows]")
            chunks.append(ChunkRef(c[0], c[1], c[2]))
        tables[name] = TableEntry(req_str(t["pk"], "pk"), tuple(req_str(c, "column") for c in t["columns"]),
                                  None if t["width"] is None else req_int(t["width"], "width"),
                                  t["rows"], t["digest"], tuple(chunks))
    seqs: dict[str, SequenceState] = {}
    for name, s in d["sequences"].items():
        if not (isinstance(s, list) and len(s) == 2):
            raise ManifestFormatError(f"sequence {name!r} must be [last_value, is_called]")
        seqs[name] = SequenceState(s[0], s[1])
    return Manifest(d["schema"], tables, seqs)


# -- commit ---------------------------------------------------------------------

@dataclass(frozen=True)
class Commit:
    parents: tuple[str, ...]
    manifest: str
    message: str
    author: str
    time: datetime                 # timezone-aware, stored as UTC
    pg_major: int                  # PostgreSQL major version that produced the data text

    def __post_init__(self) -> None:
        for p in self.parents:
            req_hash(p, "parent commit")
        if len(set(self.parents)) != len(self.parents):
            raise ManifestFormatError("a commit lists the same parent twice")
        if len(self.parents) > 2:
            raise ManifestFormatError("a commit has at most two parents")
        req_hash(self.manifest, "manifest hash")
        req_str(self.message, "message")
        req_str(self.author, "author")
        if self.time.tzinfo is None or self.time.utcoffset() is None:
            raise ManifestFormatError("commit time must include a time zone")
        req_int(self.pg_major, "PostgreSQL major version", 10)


def encode_commit(c: Commit) -> bytes:
    return canonical_json({
        "format": COMMIT_FORMAT,
        "parents": list(c.parents),
        "manifest": c.manifest,
        "message": c.message,
        "author": c.author,
        "time": c.time.astimezone(timezone.utc).strftime(_TIME_FORMAT),
        "pg_major": c.pg_major,
    })


def decode_commit(blob: bytes) -> Commit:
    d = parse_canonical(blob, "commit")
    require_fields(d, {"format", "parents", "manifest", "message", "author", "time", "pg_major"}, "commit")
    if d["format"] != COMMIT_FORMAT:
        raise ManifestFormatError(f"unsupported commit format {d['format']!r} (this pgv reads {COMMIT_FORMAT})")
    if not isinstance(d["parents"], list):
        raise ManifestFormatError("commit parents must be a list")
    try:
        when = datetime.strptime(req_str(d["time"], "time"), _TIME_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        raise ManifestFormatError(f"commit time {d['time']!r} is not in {_TIME_FORMAT} form") from None
    return Commit(tuple(d["parents"]), d["manifest"], d["message"], d["author"], when, d["pg_major"])
