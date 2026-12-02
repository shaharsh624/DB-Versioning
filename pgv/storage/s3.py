"""Object store in an S3-compatible bucket (Phase 4e, decision 51).  Optional: needs
`pip install pgv[s3]` (boto3).

URI: s3://BUCKET/PREFIX.  The endpoint (for SeaweedFS or another S3-compatible server) and the
credentials come ONLY from the environment or the provider's own configuration files, never
from pgv's records: AWS_ENDPOINT_URL (or PGV_S3_ENDPOINT), AWS_ACCESS_KEY_ID /
AWS_SECRET_ACCESS_KEY, AWS_PROFILE, ~/.aws/config...

Same object format as the folder store (zlib-compressed "kind\\npayload", named by SHA-256),
under PREFIX/objects/ab/cdef...  An S3 PUT is atomic (a reader sees no object or the whole
object) and durable when it returns, which is what the commit protocol needs.  Every get()
re-checks the hash and the kind, exactly like the folder store.

Tested against SeaweedFS (scripts/setup_test_s3.ps1), not yet against Amazon S3 itself.

Honest limits: this store does not encrypt; an encrypted remote (decision 54) wraps it and stores only
sealed bytes through put_raw/get_raw; "touch" (the GC grace period) rewrites the object's
metadata with a server-side copy, which costs one request per reused object.
"""
from __future__ import annotations

import os
import zlib
from urllib.parse import urlparse

from pgv.errors import ObjectCorruptError, ObjectNotFoundError, RepositoryError
from pgv.storage.local import object_hash_of_framed
from pgv.storage.object_store import ObjectKind, PutResult, framed, is_object_hash, object_hash


class S3ObjectStore:
    def __init__(self, bucket: str, prefix: str = "", *, client=None) -> None:
        if client is None:
            try:
                import boto3
            except ImportError:
                raise RepositoryError("S3 remotes need the optional extra: pip install pgv[s3]") from None
            endpoint = os.environ.get("PGV_S3_ENDPOINT") or os.environ.get("AWS_ENDPOINT_URL")
            client = boto3.client("s3", endpoint_url=endpoint)
        self.client = client
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.uri = f"s3://{bucket}/{self.prefix}" if self.prefix else f"s3://{bucket}"

    @classmethod
    def from_uri(cls, uri: str) -> "S3ObjectStore":
        u = urlparse(uri)
        if u.scheme != "s3" or not u.netloc or u.query or u.params:
            raise RepositoryError(f"not an S3 store address (s3://bucket/prefix): {uri!r}")
        return cls(u.netloc, u.path)

    def _key(self, hash: str) -> str:
        if not is_object_hash(hash):
            raise ValueError(f"not an object name: {hash!r}")
        return f"{self.prefix + '/' if self.prefix else ''}objects/{hash[:2]}/{hash[2:]}"

    def _missing(self, exc) -> bool:
        code = getattr(exc, "response", {}).get("Error", {}).get("Code")
        return code in ("404", "NoSuchKey", "NotFound")

    def exists(self, hash: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._key(hash))
            return True
        except Exception as exc:                       # botocore.exceptions.ClientError
            if self._missing(exc):
                return False
            raise

    def put(self, kind: ObjectKind, payload: bytes) -> PutResult:
        kind = ObjectKind(kind)
        h = object_hash(kind, payload)
        if self.exists(h):
            try:                                       # verify, never trust, an existing object
                self.get(h, kind)
                return PutResult(h, False, 0)
            except ObjectCorruptError:
                pass                                    # rewrite the good content over it
        data = zlib.compress(framed(kind, payload), 1)
        self.client.put_object(Bucket=self.bucket, Key=self._key(h), Body=data)
        return PutResult(h, True, len(data))

    def get(self, hash: str, kind: ObjectKind) -> bytes:
        kind = ObjectKind(kind)
        try:
            raw = self.client.get_object(Bucket=self.bucket, Key=self._key(hash))["Body"].read()
        except Exception as exc:
            if self._missing(exc):
                raise ObjectNotFoundError(f"object {hash} ({kind.value}) is missing from {self.uri}") from None
            raise
        try:
            obj = zlib.decompress(raw)
        except zlib.error as exc:
            raise ObjectCorruptError(f"object {hash} cannot be decompressed: {exc}") from None
        if object_hash_of_framed(obj) != hash:
            raise ObjectCorruptError(f"object {hash}: content does not match its name (damaged or altered)")
        sep = obj.find(b"\n")
        actual = obj[:sep].decode("ascii", "replace") if sep >= 0 else "?"
        if actual != kind.value:
            raise ObjectCorruptError(f"object {hash} is a {actual!r} object, expected {kind.value!r}")
        return obj[sep + 1:]

    # -- raw named bytes (encrypted remotes, decision 54) -----------------------------------
    def put_raw(self, name: str, data: bytes) -> None:
        self.client.put_object(Bucket=self.bucket, Key=self._key(name), Body=data)

    def get_raw(self, name: str) -> bytes:
        try:
            return self.client.get_object(Bucket=self.bucket, Key=self._key(name))["Body"].read()
        except Exception as exc:
            if self._missing(exc):
                raise ObjectNotFoundError(f"object {name} is missing from {self.uri}") from None
            raise

    # -- garbage collection --------------------------------------------------------------
    def touch(self, hash: str) -> None:
        key = self._key(hash)
        try:
            self.client.copy_object(Bucket=self.bucket, Key=key, CopySource={"Bucket": self.bucket, "Key": key},
                                    MetadataDirective="REPLACE")
        except Exception as exc:
            if not self._missing(exc):
                raise

    def iter_objects(self):
        start = f"{self.prefix + '/' if self.prefix else ''}objects/"
        for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=start):
            for o in page.get("Contents", []):
                rest = o["Key"][len(start):]
                h = rest.replace("/", "")
                if is_object_hash(h):
                    yield h, o["Size"], o["LastModified"].timestamp()

    def delete(self, hash: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self._key(hash))

    def temp_files(self) -> list:
        return []                                       # S3 writes are atomic: no temporary files

    # test helper: overwrite an object's stored bytes (to plant damage)
    def _overwrite_raw(self, hash: str, data: bytes) -> None:
        self.client.put_object(Bucket=self.bucket, Key=self._key(hash), Body=data)
