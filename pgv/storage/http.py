"""A team server as a remote (Phase 5b, decision 62): `https://server/api/v1/repos/NAME`.

Two small adapters let the 4e push/fetch/clone code work unchanged over HTTPS:
  HttpObjectStore   get / put / exists of objects, through the server's API (each object is checked
                    by its hash when it arrives, as with every store);
  HttpMetadata      the few metadata operations push and fetch need (branches, commit ids, record
                    commits, move a branch); the SERVER checks permissions, completeness and
                    fast-forwards (pgv/server/transfer.py).
The token comes from PGV_TOKEN or the file named by PGV_TOKEN_FILE, never from pgv's records.  Plain
http:// is refused except to this machine: a token must not cross a network unencrypted.
"""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from urllib.parse import urlparse
from uuid import UUID

from pgv.core.manifest import Commit
from pgv.errors import BranchMovedError, ObjectCorruptError, ObjectNotFoundError, RepositoryError
from pgv.storage.object_store import ObjectKind, PutResult, framed, object_hash

TOKEN_ENV, TOKEN_FILE_ENV = "PGV_TOKEN", "PGV_TOKEN_FILE"
_LOCAL = ("127.0.0.1", "localhost", "::1", "[::1]")

# Tests (and embedding) may supply the HTTP client: url -> an httpx.Client-like object
CLIENT_FACTORY = None


def is_http(uri: str) -> bool:
    return uri.startswith(("https://", "http://"))


def _token() -> str:
    path = os.environ.get(TOKEN_FILE_ENV)
    if path:
        try:
            return open(path, encoding="utf-8").read().strip()
        except OSError as exc:
            raise RepositoryError(f"cannot read the token file named by {TOKEN_FILE_ENV} ({type(exc).__name__})") \
                from None
    token = os.environ.get(TOKEN_ENV)
    if not token:
        raise RepositoryError(f"this remote is a pgv server: set {TOKEN_ENV} (or {TOKEN_FILE_ENV}) to an API token")
    return token.strip()


def split(url: str) -> tuple[str, str]:
    """https://host/api/v1/repos/NAME -> (base url of the repository's API, NAME)."""
    u = urlparse(url)
    parts = u.path.rstrip("/").split("/")
    if len(parts) < 2 or parts[-2] != "repos":
        raise RepositoryError(f"a server remote looks like https://host/api/v1/repos/NAME, not {url!r}")
    if u.scheme == "http" and u.hostname not in _LOCAL and CLIENT_FACTORY is None:
        raise RepositoryError("refusing plain http:// to another machine: the token would cross the network "
                              "unencrypted (use https://)")
    return url.rstrip("/"), parts[-1]


class _Api:
    def __init__(self, url: str) -> None:
        self.url, self.repo = split(url)
        if CLIENT_FACTORY is not None:
            self.client = CLIENT_FACTORY(self.url)
        else:
            try:
                import httpx
            except ImportError:
                raise RepositoryError("server remotes need httpx: pip install pgv[server]") from None
            self.client = httpx.Client(timeout=120)
        self.headers = {"Authorization": f"Bearer {_token()}"}

    def call(self, method: str, path: str, **kw):
        r = self.client.request(method, self.url + path, headers=self.headers, **kw)
        if r.status_code >= 400:
            try:
                msg = r.json().get("error", r.text)
            except ValueError:
                msg = r.text
            # only a DOWNLOAD's 404 means "no such object"; elsewhere a 404 is the server's way of saying
            # "no repository you may use this way", which must never look like a missing object
            if r.status_code == 404 and method == "GET" and path.startswith("/objects/") and msg == "no such object":
                raise ObjectNotFoundError(f"the server has no object {path.rsplit('/', 1)[-1]}")
            if r.status_code == 409:
                raise BranchMovedError(f"server: {msg}")
            raise RepositoryError(f"server refused ({r.status_code}): {msg}")
        return r


class HttpObjectStore:
    def __init__(self, url: str, api: _Api | None = None) -> None:
        self.api = api or _Api(url)
        self.uri = self.api.url
        self._present: set[str] = set()

    def prime(self, hashes) -> None:
        """Ask once which of `hashes` the server already has (instead of one request each)."""
        hashes = list(dict.fromkeys(hashes))
        for i in range(0, len(hashes), 5000):
            batch = hashes[i:i + 5000]
            missing = set(self.api.call("POST", "/objects/missing", json={"hashes": batch}).json())
            self._present |= {h for h in batch if h not in missing}

    def exists(self, hash: str) -> bool:
        if hash in self._present:
            return True
        # the server's answer does not depend on the kind in the URL: one request is enough
        r = self.api.client.request("HEAD", f"{self.api.url}/objects/chunk/{hash}", headers=self.api.headers)
        if r.status_code == 200:
            self._present.add(hash)
            return True
        if r.status_code != 404:
            raise RepositoryError(f"server refused ({r.status_code})")
        return False

    def get(self, hash: str, kind: ObjectKind) -> bytes:
        kind = ObjectKind(kind)
        payload = self.api.call("GET", f"/objects/{kind.value}/{hash}").content
        if hashlib.sha256(framed(kind, payload)).hexdigest() != hash:
            raise ObjectCorruptError(f"object {hash} from the server does not match its name")
        return payload

    def put(self, kind: ObjectKind, payload: bytes) -> PutResult:
        kind = ObjectKind(kind)
        h = object_hash(kind, payload)
        created = self.api.call("PUT", f"/objects/{kind.value}/{h}", content=payload).json()["created"]
        self._present.add(h)
        return PutResult(h, created, len(payload) if created else 0)


@dataclass(frozen=True)
class _Info:
    id: UUID | str
    name: str
    store_uri: str
    schema_name: str
    tracking: bool = False
    encryption_check: str | None = None


class HttpMetadata:
    """The metadata operations remote.py needs, done by the server."""

    def __init__(self, url: str, api: _Api | None = None) -> None:
        self.api = api or _Api(url)

    def migrate(self) -> int:
        return 0

    def get_repository(self, name: str):
        i = self.api.call("GET", "/info").json()
        return _Info(i["name"], i["name"], self.api.url, i["schema"])

    def create_repository(self, name, store_uri, schema_name, worktree=None):
        raise RepositoryError(f"the server has no repository {name!r}: a server administrator creates it first")

    def commit_ids(self, repo) -> set[str]:
        return set(self.api.call("GET", "/commit-ids").json())

    def branches(self, repo) -> dict[str, str]:
        return self.api.call("GET", "/refs").json()["branches"]

    def branch_head(self, repo, branch: str) -> str | None:
        return self.branches(repo).get(branch)

    def register_commits(self, repo, commits: list[tuple[str, Commit]]) -> None:
        ids = [c for c, _ in commits]
        for i in range(0, len(ids), 5000):
            self.api.call("POST", "/commits", json={"commits": ids[i:i + 5000]})

    def move_branch(self, repo, branch: str, expected: str | None, new: str) -> None:
        self.api.call("POST", f"/branches/{branch}", json={"expected": expected, "new": new})

    def set_encryption_check(self, repo, value: str) -> None:
        raise RepositoryError("a pgv server encrypts its own store (decision 61); --encrypted is for folder/S3 remotes")


def open_http(url: str) -> tuple[HttpObjectStore, HttpMetadata]:
    api = _Api(url)
    return HttpObjectStore(url, api), HttpMetadata(url, api)
