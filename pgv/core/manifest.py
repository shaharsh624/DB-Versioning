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
    canonical_json, parse_canonical, req_hash, req_int, req_list, req_str, require_fields,
)
from pgv.errors import ManifestFormatError

MANIFEST_FORMAT = "pgv-manifest/1"     # every table keyed by one integer column (byte-identical to Phase 1)
MANIFEST_FORMAT_2 = "pgv-manifest/2"   # some table has a uuid / hash / composite key (Phase 4c)
MANIFEST_FORMAT_3 = "pgv-manifest/3"   # every chunk also carries the SHA-256 of its rows' text (4f, decision 53)
KEY_KINDS = ("int", "uuid", "hash")
COMMIT_FORMAT = "pgv-commit/1"
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


# -- manifest -------------------------------------------------------------------

@dataclass(frozen=True)
class ChunkRef:
    bucket: int
    hash: str
    rows: int
    digest: str | None = None        # SHA-256 of the chunk's COPY lines (format 3): lets an unchanged key
                                     # range be recognised, and its chunk reused, WITHOUT opening the chunk


@dataclass(frozen=True)
class TableEntry:
    pk: tuple[str, ...]              # primary-key columns in key order (a plain str is accepted for one)
    columns: tuple[str, ...]         # COPY column order
    width: int | None                # int/uuid keys: range width; hash keys: bucket bits; None until rows exist
    rows: int
    digest: str                      # SHA-256 of all COPY lines in chunk order
    chunks: tuple[ChunkRef, ...]
    key_kind: str = "int"            # int | uuid | hash (pgv/core/keys.py)

    def __post_init__(self) -> None:
        if isinstance(self.pk, str):
            object.__setattr__(self, "pk", (self.pk,))
        if not self.columns or len(set(self.columns)) != len(self.columns):
            raise ManifestFormatError(f"columns must be non-empty and unique: {self.columns}")
        if not self.pk or not set(self.pk) <= set(self.columns):
            raise ManifestFormatError(f"primary key {self.pk!r} is not made of the columns")
        if self.key_kind not in KEY_KINDS:
            raise ManifestFormatError(f"unknown key kind {self.key_kind!r}")
        if self.key_kind in ("int", "uuid") and len(self.pk) != 1:
            raise ManifestFormatError(f"a {self.key_kind} key has exactly one column")
        req_hash(self.digest, "table digest")
        req_int(self.rows, "table rows", 0)
        if self.width is None:
            if self.rows or self.chunks:
                raise ManifestFormatError("a table with rows must have a key-range width")
        elif self.key_kind in ("int", "uuid"):
            req_int(self.width, "width", 1)
        else:
            req_int(self.width, "bucket bits", 0)
            if self.width > 24:
                raise ManifestFormatError(f"bucket bits {self.width} out of range (0-24)")

        prev = None
        for c in self.chunks:
            req_int(c.bucket, "bucket")
            req_hash(c.hash, "chunk hash")
            req_int(c.rows, "chunk rows", 1)
            if c.digest is not None:
                req_hash(c.digest, "chunk row digest")
            if prev is not None and c.bucket <= prev:
                raise ManifestFormatError(f"chunk buckets not strictly increasing ({prev} then {c.bucket})")
            prev = c.bucket
        if sum(c.rows for c in self.chunks) != self.rows:
            raise ManifestFormatError(f"chunk rows add up to {sum(c.rows for c in self.chunks)}, table says {self.rows}")

    @property
    def simple(self) -> bool:
        """Keyed by one integer column: written exactly as in Phase 1."""
        return self.key_kind == "int" and len(self.pk) == 1

    def key_spec(self):
        from pgv.core.keys import KeySpec
        return KeySpec(self.key_kind, self.pk, self.width if self.width is not None else 0)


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
    # format 3 only when EVERY chunk has its row digest (what every capture now writes); a manifest
    # built without them keeps the older format byte for byte
    chunks = [c for t in m.tables.values() for c in t.chunks]
    v3 = bool(chunks) and all(c.digest is not None for c in chunks)
    v2 = v3 or not all(t.simple for t in m.tables.values())

    def table(t: TableEntry) -> dict:
        out = {"pk": t.pk[0] if len(t.pk) == 1 else list(t.pk), "columns": list(t.columns), "width": t.width,
               "rows": t.rows, "digest": t.digest,
               "chunks": [[c.bucket, c.hash, c.rows] + ([c.digest] if v3 else []) for c in t.chunks]}
        if v2:
            out["key"] = t.key_kind
        return out
    return canonical_json({
        "format": MANIFEST_FORMAT_3 if v3 else MANIFEST_FORMAT_2 if v2 else MANIFEST_FORMAT,
        "schema": m.schema,
        "tables": {name: table(t) for name, t in m.tables.items()},
        "sequences": {name: [s.last_value, s.is_called] for name, s in m.sequences.items()},
    })


def decode_manifest(blob: bytes) -> Manifest:
    d = parse_canonical(blob, "manifest")
    require_fields(d, {"format", "schema", "tables", "sequences"}, "manifest")
    if d["format"] not in (MANIFEST_FORMAT, MANIFEST_FORMAT_2, MANIFEST_FORMAT_3):
        raise ManifestFormatError(f"unsupported manifest format {d['format']!r} (this pgv reads "
                                  f"{MANIFEST_FORMAT}, {MANIFEST_FORMAT_2} and {MANIFEST_FORMAT_3})")
    v3 = d["format"] == MANIFEST_FORMAT_3
    v2 = v3 or d["format"] == MANIFEST_FORMAT_2
    if not isinstance(d["tables"], dict) or not isinstance(d["sequences"], dict):
        raise ManifestFormatError("manifest tables/sequences must be objects")
    tables: dict[str, TableEntry] = {}
    for name, t in d["tables"].items():
        if not isinstance(t, dict):
            raise ManifestFormatError(f"table {name!r} must be an object")
        require_fields(t, {"pk", "columns", "width", "rows", "digest", "chunks"} | ({"key"} if v2 else set()),
                       f"table {name!r}")
        if not isinstance(t["columns"], list) or not isinstance(t["chunks"], list):
            raise ManifestFormatError(f"table {name!r}: columns and chunks must be lists")
        chunks = []
        for c in t["chunks"]:
            if not (isinstance(c, list) and len(c) == (4 if v3 else 3)):
                raise ManifestFormatError(f"table {name!r}: chunk entry {c!r} must be [bucket, hash, rows"
                                          f"{', row digest' if v3 else ''}]")
            chunks.append(ChunkRef(c[0], c[1], c[2], req_hash(c[3], "chunk row digest") if v3 else None))
        pk = (req_str(t["pk"], "pk"),) if isinstance(t["pk"], str) else             tuple(req_str(x, "pk column") for x in req_list(t["pk"], "pk"))
        if isinstance(t["pk"], list) and len(pk) < 2:
            raise ManifestFormatError(f"table {name!r}: a one-column primary key is written as a string")
        tables[name] = TableEntry(pk, tuple(req_str(c, "column") for c in t["columns"]),
                                  None if t["width"] is None else req_int(t["width"], "width"),
                                  t["rows"], t["digest"], tuple(chunks), req_str(t["key"], "key") if v2 else "int")
    seqs: dict[str, SequenceState] = {}
    for name, s in d["sequences"].items():
        if not (isinstance(s, list) and len(s) == 2):
            raise ManifestFormatError(f"sequence {name!r} must be [last_value, is_called]")
        seqs[name] = SequenceState(s[0], s[1])
    return Manifest(d["schema"], tables, seqs)


def same_state(a: Manifest, b: Manifest) -> bool:
    """The same database state, whatever the manifest format: the chunks' row digests (format 3)
    describe the chunks, they are not part of the state.  So the first commit after upgrading pgv
    still says "nothing to commit" for an unchanged database."""
    def plain(m: Manifest):
        return (m.schema, m.sequences, {n: (t.pk, t.columns, t.width, t.rows, t.digest, t.key_kind,
                                            tuple((c.bucket, c.hash, c.rows) for c in t.chunks))
                                        for n, t in m.tables.items()})
    return plain(a) == plain(b)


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
