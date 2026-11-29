"""A local object store with a remote store behind it (partial clone, decision 51).

Reads try the local store first; a missing object is downloaded from the remote (verified
there by its hash), stored locally (hashed again), then returned.  Everything else (writes,
garbage collection) is purely local.  So a partial clone downloads exactly the chunks that a
restore, checkout, diff or commit actually reads, once.
"""
from __future__ import annotations

from pgv.errors import ObjectNotFoundError
from pgv.storage.object_store import ObjectKind, ObjectStore, PutResult


class LazyObjectStore:
    def __init__(self, local, remote: ObjectStore) -> None:
        self.local = local
        self.remote = remote
        self.downloaded: list[str] = []          # what was fetched on demand (tests, reports)

    @property
    def root(self):
        return self.local.root

    def put(self, kind: ObjectKind, payload: bytes) -> PutResult:
        return self.local.put(kind, payload)

    def get(self, hash: str, kind: ObjectKind) -> bytes:
        try:
            return self.local.get(hash, kind)
        except ObjectNotFoundError:
            payload = self.remote.get(hash, kind)        # raises if the remote lacks it too
            self.local.put(kind, payload)
            self.downloaded.append(hash)
            return payload

    def exists(self, hash: str) -> bool:
        return self.local.exists(hash) or self.remote.exists(hash)

    # garbage collection, doctor: local only
    def touch(self, hash: str) -> None:
        self.local.touch(hash)

    def iter_objects(self):
        return self.local.iter_objects()

    def delete(self, hash: str) -> None:
        self.local.delete(hash)

    def temp_files(self):
        return self.local.temp_files()
