"""What every object store must provide, independent of where bytes live.

An *object* is an immutable piece of repository content: a data chunk, a
schema description, a manifest or a commit.  Its name is the SHA-256 hash of
its bytes ("content addressing"), which gives three properties for free:

  * the same content is stored once, however many commits use it;
  * a name can never point at different content later (immutability);
  * anyone can re-hash the bytes on read and detect corruption.

The hash covers the object's KIND as well as its payload, so a chunk can never
be mistaken for a manifest that happens to have the same bytes.

Core logic only talks to this Protocol; the local-disk implementation lives in
local.py and an S3-like one can be added later without touching the core.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from enum import Enum
from typing import Protocol, runtime_checkable


class ObjectKind(str, Enum):
    CHUNK = "chunk"
    SCHEMA = "schema"
    MANIFEST = "manifest"
    COMMIT = "commit"


_HASH_RE = re.compile(r"[0-9a-f]{64}")


def is_object_hash(value: object) -> bool:
    """True for a well-formed object name: 64 lowercase hex characters."""
    return isinstance(value, str) and _HASH_RE.fullmatch(value) is not None


def framed(kind: ObjectKind, payload: bytes) -> bytes:
    """The exact bytes that are hashed and stored: kind, newline, payload."""
    return kind.value.encode("ascii") + b"\n" + payload


def object_hash(kind: ObjectKind, payload: bytes) -> str:
    """Name an object would get, without storing it."""
    return hashlib.sha256(framed(kind, payload)).hexdigest()


@dataclass(frozen=True)
class PutResult:
    hash: str
    created: bool        # False when an identical object was already stored
    stored_bytes: int    # bytes on disk after compression (0 if not newly written)


@runtime_checkable
class ObjectStore(Protocol):
    def put(self, kind: ObjectKind, payload: bytes) -> PutResult:
        """Store an object durably and return its name.  When this returns,
        the object survives a crash.  Storing existing content is a no-op."""
        ...

    def get(self, hash: str, kind: ObjectKind) -> bytes:
        """Return the payload, after checking it still hashes to `hash` and is
        of `kind`.  Raises ObjectNotFoundError or ObjectCorruptError."""
        ...

    def exists(self, hash: str) -> bool:
        """Cheap presence check (does not verify content)."""
        ...
