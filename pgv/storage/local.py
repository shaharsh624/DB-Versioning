"""Object store on the local filesystem.

Layout: <root>/objects/ab/cdef0123...  (first two hex characters as a folder,
like Git, so no single folder holds millions of files).  Each file holds the
framed object (kind + newline + payload) compressed with zlib level 1, which
E2 measured as ~2-4x smaller at negligible CPU cost.

Crash safety ("write to a temporary name, then rename"):
  1. write the compressed bytes to a temporary file in the same folder;
  2. flush Python's buffer and fsync (ask the OS to put the bytes on disk);
  3. os.replace() the temp file onto the final name.  A rename within one
     folder is atomic: a reader sees either no file or the complete file,
     never half of one;
  4. fsync the folder so the rename itself is on disk (POSIX only, see below).
If anything fails, the temp file is deleted and the error is raised.  A crash
between steps can leave a temp file behind (harmless, never read: names
starting with "." are ignored) but never a partial object under a real name.

Windows limit (honest): Windows cannot fsync a folder from Python.  NTFS
journals the rename, so after a crash the folder is consistent, but the very
last rename before a power cut may be lost.  That loses an object, which is
safe: the commit protocol publishes a commit only after every object it uses
is stored, and a lost object is detected by verify/restore, never used.
"""
from __future__ import annotations

import hashlib
import os
import uuid
import zlib
from pathlib import Path

from pgv.errors import ObjectCorruptError, ObjectNotFoundError
from pgv.storage.object_store import ObjectKind, PutResult, framed, is_object_hash, object_hash

_TMP_PREFIX = ".tmp-"


class LocalObjectStore:
    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)
        self.objects = self.root / "objects"
        self.objects.mkdir(parents=True, exist_ok=True)

    # -- naming --------------------------------------------------------------
    def path_for(self, hash: str) -> Path:
        if not is_object_hash(hash):
            # also stops path tricks such as "../../etc" reaching the filesystem
            raise ValueError(f"not an object name: {hash!r}")
        return self.objects / hash[:2] / hash[2:]

    # -- public API ----------------------------------------------------------
    def exists(self, hash: str) -> bool:
        return self.path_for(hash).is_file()

    def put(self, kind: ObjectKind, payload: bytes) -> PutResult:
        kind = ObjectKind(kind)
        h = object_hash(kind, payload)
        target = self.path_for(h)
        if target.is_file():
            # Already stored.  Verify it rather than trust it: an object that
            # was damaged on disk must not be silently reused by a new commit.
            # Cost: one read + decompress + hash of an existing chunk, which
            # E2 measured at ~1.8 GB/s for SHA-256.
            try:
                self.get(h, kind)
                self.touch(h)                         # reused: restart its garbage-collection grace period
                return PutResult(h, False, 0)
            except ObjectCorruptError:
                pass   # fall through and rewrite the good content over it
        data = zlib.compress(framed(kind, payload), 1)
        self._write_atomic(target, data)
        return PutResult(h, True, len(data))

    def get(self, hash: str, kind: ObjectKind) -> bytes:
        kind = ObjectKind(kind)
        path = self.path_for(hash)
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raise ObjectNotFoundError(f"object {hash} ({kind.value}) is missing from {self.objects}") from None
        try:
            obj = zlib.decompress(raw)
        except zlib.error as exc:
            raise ObjectCorruptError(f"object {hash} cannot be decompressed: {exc}") from None
        if object_hash_of_framed(obj) != hash:
            raise ObjectCorruptError(f"object {hash}: content does not match its name (damaged or altered)")
        sep = obj.find(b"\n")
        actual_kind = obj[:sep].decode("ascii", "replace") if sep >= 0 else "?"
        if actual_kind != kind.value:
            raise ObjectCorruptError(f"object {hash} is a {actual_kind!r} object, expected {kind.value!r}")
        return obj[sep + 1:]

    # -- raw named bytes (encrypted remotes, decision 54: the name is not the content's hash) --------
    def put_raw(self, name: str, data: bytes) -> None:
        self._write_atomic(self.path_for(name), data)

    def get_raw(self, name: str) -> bytes:
        try:
            return self.path_for(name).read_bytes()
        except FileNotFoundError:
            raise ObjectNotFoundError(f"object {name} is missing from {self.objects}") from None

    def touch(self, hash: str) -> None:
        """Mark an existing object as just used (garbage collection keeps recently
        used objects for a grace period, decision 38)."""
        try:
            os.utime(self.path_for(hash))
        except FileNotFoundError:
            pass

    def iter_objects(self):
        """(hash, size in bytes, modification time) of every stored object."""
        for folder in self.objects.iterdir():
            if not folder.is_dir() or len(folder.name) != 2:
                continue
            for f in folder.iterdir():
                if f.name.startswith(_TMP_PREFIX) or not f.is_file():
                    continue
                st = f.stat()
                yield folder.name + f.name, st.st_size, st.st_mtime

    def delete(self, hash: str) -> None:
        """Permanently remove an object (only garbage collection calls this)."""
        try:
            self.path_for(hash).unlink()
        except FileNotFoundError:
            pass

    def temp_files(self) -> list[Path]:
        """Leftover temporary files (used by tests and a future cleanup command)."""
        return sorted(p for p in self.objects.rglob(f"{_TMP_PREFIX}*") if p.is_file())

    # -- internals -----------------------------------------------------------
    def _write_atomic(self, target: Path, data: bytes) -> None:
        folder = target.parent
        folder.mkdir(exist_ok=True)
        tmp = folder / f"{_TMP_PREFIX}{uuid.uuid4().hex}"
        try:
            with open(tmp, "xb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.replace(tmp, target)
            except PermissionError:
                # Windows refuses to replace a file another process has open.
                # If that file is a complete, valid copy (same name => same
                # content), the object is stored and we are done.
                if not self._valid_file(target):
                    raise
            _fsync_dir(folder)
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass

    def _valid_file(self, path: Path) -> bool:
        try:
            return object_hash_of_framed(zlib.decompress(path.read_bytes())) == path.parent.name + path.name
        except (OSError, zlib.error):
            return False


def object_hash_of_framed(obj: bytes) -> str:
    """Name of an already framed object (kind + newline + payload)."""
    return hashlib.sha256(obj).hexdigest()


def _fsync_dir(folder: Path) -> None:
    if os.name == "nt":
        return   # not possible on Windows; see module docstring
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
