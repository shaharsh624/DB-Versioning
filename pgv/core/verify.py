"""Checking a commit's stored objects without any database ("fsck").

For one commit, checks that every object it needs is present, undamaged (its
bytes still hash to its name), of the right kind and well formed, and that the
chunks really add up to what the manifest promises:
  * chunk row counts and key ranges match the manifest;
  * the primary key printed in every COPY line equals the key stored in the
    chunk's key block (identity depends on that block);
  * each table's fingerprint recomputed from its chunks equals the manifest's.
Problems are COLLECTED, not raised one by one, so one run reports everything.
Messages name objects and tables, never row contents.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from pgv.core.chunks import LineDigest, bucket_range, decode_chunk
from pgv.core.restorer import load_commit
from pgv.errors import ChunkFormatError, ManifestFormatError, ObjectCorruptError, ObjectNotFoundError
from pgv.storage.object_store import ObjectKind, ObjectStore

_OBJECT_ERRORS = (ObjectNotFoundError, ObjectCorruptError, ChunkFormatError, ManifestFormatError)


@dataclass
class VerifyReport:
    commit: str
    problems: list[str] = field(default_factory=list)
    chunks_checked: int = 0
    rows_checked: int = 0

    @property
    def ok(self) -> bool:
        return not self.problems


def verify_commit(store: ObjectStore, commit_hash: str) -> VerifyReport:
    report = VerifyReport(commit_hash)
    try:
        loaded = load_commit(store, commit_hash)
    except _OBJECT_ERRORS as exc:
        report.problems.append(f"{type(exc).__name__}: {exc}")
        return report
    for qname, entry in loaded.manifest.tables.items():
        pk_index = entry.columns.index(entry.pk)
        digest = LineDigest()
        table_ok = True
        for ref in entry.chunks:
            where = f"{qname} chunk {ref.hash[:12]} (bucket {ref.bucket})"
            try:
                chunk = decode_chunk(store.get(ref.hash, ObjectKind.CHUNK))
            except _OBJECT_ERRORS as exc:
                report.problems.append(f"{where}: {type(exc).__name__}: {exc}")
                table_ok = False
                continue
            report.chunks_checked += 1
            lo, hi = bucket_range(ref.bucket, entry.width)
            if chunk.rows != ref.rows:
                report.problems.append(f"{where}: holds {chunk.rows} rows, manifest says {ref.rows}")
                table_ok = False
            if chunk.keys[0] < lo or chunk.keys[-1] > hi:
                report.problems.append(f"{where}: keys outside the bucket's range")
                table_ok = False
            for i, (key, line) in enumerate(zip(chunk.keys, chunk.lines())):
                field_ = line.split(b"\t", pk_index + 1)[pk_index]
                try:
                    printed = int(field_)
                except ValueError:
                    printed = None
                if printed != key:
                    report.problems.append(f"{where}: row {i} has a key block entry that differs from its line")
                    table_ok = False
                    break
            digest.update(chunk.data, chunk.rows)
            report.rows_checked += chunk.rows
        if table_ok and (digest.rows != entry.rows or digest.hexdigest() != entry.digest):
            report.problems.append(f"{qname}: chunks do not add up to the manifest's fingerprint")
    return report
