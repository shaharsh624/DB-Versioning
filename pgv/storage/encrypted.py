"""Client-side encryption of a remote object store (Phase 4f, decision 54).  Optional: needs
`pip install pgv[encryption]` (the `cryptography` package; Python has no AES of its own).

Wraps the remote's raw store.  pgv still asks for objects by their normal name (the SHA-256 of
kind + content); this wrapper translates:

  remote name   HMAC-SHA256(name key, normal name).  Without the key the names are meaningless,
                so nobody holding the remote can CONFIRM A GUESS ("is this exact row in there?")
                by hashing it.  Same object, same name: deduplication still works.
  remote bytes  b"PGVE1" + nonce (12 bytes) + AES-256-GCM(object, associated data = remote name).
                GCM is AUTHENTICATED: a changed byte, or an object moved to another name, fails to
                decrypt instead of producing garbage.  After decrypting, the normal name and kind are
                checked again, exactly like every other store.
  nonce         HMAC(nonce key, normal name)[:12]: two different objects never share a nonce (the
                one rule AES-GCM must never break), without needing a random source; the same object
                encrypts to the same bytes, which reveals only "these two objects are equal" (the names
                reveal that anyway).  A retried push writes nothing because existing objects are
                recognised by name, as with every store.

Keys: ONE 32-byte master key, read from the file named by PGV_ENCRYPTION_KEY_FILE (64 hex
characters) or from PGV_ENCRYPTION_KEY, never stored by pgv.  HKDF-SHA256 derives independent
keys for encryption, names, nonces and a KEY CHECK VALUE that the remote's metadata keeps, so a
wrong key is refused at once with a clear message.

Honest limits: losing the key loses the remote's data for good; object sizes and counts stay
visible; the remote metadata database (branch names, commit messages, authors) is not encrypted.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import zlib

from pgv.errors import ObjectCorruptError, ObjectNotFoundError, RepositoryError
from pgv.storage.object_store import ObjectKind, PutResult, framed, is_object_hash, object_hash

_MAGIC = b"PGVE1"
KEY_ENV, KEY_FILE_ENV = "PGV_ENCRYPTION_KEY", "PGV_ENCRYPTION_KEY_FILE"


def _aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise RepositoryError("encrypted remotes need the optional extra: pip install pgv[encryption]") from None
    return AESGCM


def load_master_key(file_env: str = KEY_FILE_ENV, key_env: str = KEY_ENV) -> bytes:
    """The master key from the environment (a key file, or the key itself), never from pgv's records."""
    path = os.environ.get(file_env)
    text = None
    if path:
        try:
            text = open(path, encoding="ascii").read().strip()
        except OSError as exc:
            raise RepositoryError(f"cannot read the encryption key file named by {file_env} "
                                  f"({type(exc).__name__})") from None
    elif os.environ.get(key_env):
        text = os.environ[key_env].strip()
    if text is None:
        raise RepositoryError(f"an encryption key is needed: set {file_env} (a file holding the key) "
                              f"or {key_env}")
    try:
        key = bytes.fromhex(text)
    except ValueError:
        key = b""
    if len(key) != 32:
        raise RepositoryError("an encryption key is 32 bytes written as 64 hexadecimal characters "
                              "(make one with `pgv remote keygen`)")
    return key


def new_master_key() -> str:
    return os.urandom(32).hex()


def _derive(master: bytes, purpose: bytes) -> bytes:
    """HKDF-SHA256 (RFC 5869) with one 32-byte output block per purpose."""
    prk = hmac.new(b"pgv-remote-encryption", master, hashlib.sha256).digest()
    return hmac.new(prk, purpose + b"\x01", hashlib.sha256).digest()


def key_check_value(master: bytes) -> str:
    return hmac.new(_derive(master, b"check"), b"pgv key check", hashlib.sha256).hexdigest()


class EncryptedStore:
    def __init__(self, raw, master: bytes) -> None:
        if not (hasattr(raw, "put_raw") and hasattr(raw, "get_raw")):
            raise RepositoryError("this kind of object store cannot hold encrypted objects")
        self.raw = raw
        self.uri = getattr(raw, "uri", None) or str(getattr(raw, "root", "?"))
        self._aead = _aesgcm()(_derive(master, b"encrypt"))
        self._names = _derive(master, b"names")
        self._nonces = _derive(master, b"nonces")

    def remote_name(self, hash: str) -> str:
        if not is_object_hash(hash):
            raise ValueError(f"not an object name: {hash!r}")
        return hmac.new(self._names, hash.encode("ascii"), hashlib.sha256).hexdigest()

    def exists(self, hash: str) -> bool:
        return self.raw.exists(self.remote_name(hash))

    def put(self, kind: ObjectKind, payload: bytes) -> PutResult:
        kind = ObjectKind(kind)
        h = object_hash(kind, payload)
        name = self.remote_name(h)
        if self.raw.exists(name):
            try:
                self.get(h, kind)                       # verify, never trust, an existing object
                return PutResult(h, False, 0)
            except ObjectCorruptError:
                pass
        nonce = hmac.new(self._nonces, h.encode("ascii"), hashlib.sha256).digest()[:12]
        sealed = self._aead.encrypt(nonce, zlib.compress(framed(kind, payload), 1), name.encode("ascii"))
        data = _MAGIC + nonce + sealed
        self.raw.put_raw(name, data)
        return PutResult(h, True, len(data))

    def get(self, hash: str, kind: ObjectKind) -> bytes:
        kind = ObjectKind(kind)
        name = self.remote_name(hash)
        try:
            data = self.raw.get_raw(name)
        except ObjectNotFoundError:
            raise ObjectNotFoundError(f"object {hash} ({kind.value}) is missing from the encrypted store "
                                      f"{self.uri}") from None
        if not data.startswith(_MAGIC) or len(data) < len(_MAGIC) + 12 + 16:
            raise ObjectCorruptError(f"object {hash}: not an encrypted pgv object")
        nonce, sealed = data[len(_MAGIC):len(_MAGIC) + 12], data[len(_MAGIC) + 12:]
        try:
            obj = zlib.decompress(self._aead.decrypt(nonce, sealed, name.encode("ascii")))
        except Exception:                               # InvalidTag (wrong key, damage, swap) or bad zlib
            raise ObjectCorruptError(f"object {hash} cannot be decrypted: damaged, moved, or another key") from None
        if hashlib.sha256(obj).hexdigest() != hash:
            raise ObjectCorruptError(f"object {hash}: decrypted content does not match its name")
        sep = obj.find(b"\n")
        actual = obj[:sep].decode("ascii", "replace") if sep >= 0 else "?"
        if actual != kind.value:
            raise ObjectCorruptError(f"object {hash} is a {actual!r} object, expected {kind.value!r}")
        return obj[sep + 1:]
