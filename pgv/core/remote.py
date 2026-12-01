"""Remote repositories: push, fetch, clone (Phase 4e, decision 51).

A remote is another pgv repository: an OBJECT STORE (a folder, e.g. on a network share,
or an S3-compatible bucket) plus a METADATA DATABASE (PostgreSQL) holding its commits and
branches.  Like Git:

  push BRANCH   1. upload every object reachable from the branch that the remote lacks;
                2. record those commits in the remote metadata (parents first);
                3. LAST, compare-and-swap the remote branch, only as a fast-forward.
                An interrupted push leaves at most orphan objects and unreferenced commit
                rows on the remote, never a branch pointing at missing data; running it
                again just continues (an object that arrived is identical whoever sent it).
  fetch         copy the remote's new commits (and their objects) here, record them, then
                set the read-only remote-tracking names "origin/main"...; merge them with
                the ordinary three-way merge.
  clone         a new local repository + fetch + checkout.  PARTIAL clone: fetch commits,
                manifests and schemas only; chunks are downloaded the first time a restore or
                checkout needs them (storage/lazy.py).

Every object is copied with the stores' ordinary get() and put(): get() checks the hash at
the source, put() hashes again at the destination, so a damaged object is never passed on.

Credentials are never stored: a remote's metadata connection string is kept without a
password (PGPASSWORD or PostgreSQL's password file supply it); S3 keys come from the
environment or the provider's own configuration files.

Not in this phase (plan section 12, honest): objects are NOT encrypted on the remote.  Before
pushing data to a shared or cloud store, add client-side encryption.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from pgv.core.ancestry import Ancestry
from pgv.core.manifest import Commit, decode_commit, decode_manifest
from pgv.core.metadata import MetadataStore, RepositoryInfo
from pgv.core.repository import Repository
from pgv.errors import RepositoryError
from pgv.storage.local import LocalObjectStore
from pgv.storage.object_store import ObjectKind, ObjectStore


def open_store(uri: str) -> ObjectStore:
    """`s3://bucket/prefix` (needs the optional extra pgv[s3]) or a folder path."""
    if uri.startswith("s3://"):
        from pgv.storage.s3 import S3ObjectStore          # optional dependency (boto3)
        return S3ObjectStore.from_uri(uri)
    return LocalObjectStore(uri[len("file://"):] if uri.startswith("file://") else uri)


@dataclass
class RemoteSide:
    name: str
    store: ObjectStore                 # the raw store until info() has checked encryption, then the right one
    meta: MetadataStore
    repo_name: str
    encrypted: bool = False            # what THIS side expects (the remote entry, or clone --encrypted)

    def info(self, *, create_like: Repository | None = None) -> RepositoryInfo:
        """The remote repository (created when pushing to an empty remote), after checking that its
        encryption matches what this side expects, and with `store` decrypting when it must."""
        self.meta.migrate()
        created = False
        try:
            info = self.meta.get_repository(self.repo_name)
        except RepositoryError:
            if create_like is None:
                raise RepositoryError(f"remote {self.name!r} has no repository named {self.repo_name!r}") from None
            info = self.meta.create_repository(self.repo_name, _uri_of(self.store), create_like.info.schema_name)
            created = True
        if create_like is not None and info.schema_name != create_like.info.schema_name:
            raise RepositoryError(f"remote {self.name!r} versions schema {info.schema_name!r}, this repository "
                                  f"versions {create_like.info.schema_name!r}; they are not the same repository")
        if self.encrypted or info.encryption_check:
            from pgv.storage.encrypted import EncryptedStore, key_check_value, load_master_key
            if not self.encrypted:
                raise RepositoryError(f"remote {self.name!r} is encrypted; add it with --encrypted (and its key)")
            master = load_master_key()
            check = key_check_value(master)
            if info.encryption_check is None:
                if not (created or not self.meta.commit_ids(info.id)):
                    raise RepositoryError(f"remote {self.name!r} already holds unencrypted commits; "
                                          f"it cannot become encrypted")
                self.meta.set_encryption_check(info.id, check)
            elif info.encryption_check != check:
                raise RepositoryError(f"the encryption key does not match remote {self.name!r} (wrong key)")
            if not isinstance(self.store, EncryptedStore):
                self.store = EncryptedStore(self.store, master)
        return info


def _uri_of(store: ObjectStore) -> str:
    return getattr(store, "uri", None) or str(getattr(store, "root", "?"))


def add_remote(repo: Repository, name: str, store_uri: str, metadata_dsn: str | None, remote_repo: str | None = None,
               *, encrypted: bool = False) -> None:
    from pgv.storage.http import is_http, split
    if is_http(store_uri):                    # a pgv server: it holds the metadata itself (decision 62)
        if encrypted:
            raise RepositoryError("a pgv server encrypts its own store (decision 61); --encrypted is for folder/S3 "
                                  "remotes")
        metadata_dsn, remote_repo = "", split(store_uri)[1]
    elif not metadata_dsn:
        raise RepositoryError("a folder or S3 remote also needs its metadata database (--remote-meta)")
    repo.meta.add_remote(repo.id, name, store_uri, metadata_dsn, remote_repo or repo.info.name, encrypted)


def _side(name: str, store_uri: str, dsn: str, remote_repo: str, encrypted: bool) -> RemoteSide:
    from pgv.storage.http import is_http, open_http
    if is_http(store_uri):
        store, meta = open_http(store_uri)
        return RemoteSide(name, store, meta, remote_repo, encrypted)
    return RemoteSide(name, open_store(store_uri), MetadataStore(dsn), remote_repo, encrypted)


def remote(repo: Repository, name: str) -> RemoteSide:
    found = repo.meta.remotes(repo.id).get(name)
    if found is None:
        raise RepositoryError(f"no remote named {name!r} (add one with `pgv remote add`)")
    store_uri, dsn, remote_repo, encrypted = found
    return _side(name, store_uri, dsn, remote_repo, encrypted)


def remote_store(repo: Repository, name: str) -> ObjectStore:
    """The remote's store, decrypting if it is encrypted (a partial clone's lazy store reads from it)."""
    r = remote(repo, name)
    r.info()
    return r.store


# -- moving objects ------------------------------------------------------------------------

@dataclass
class Transfer:
    commits: int = 0
    objects: int = 0              # objects actually written at the destination
    bytes: int = 0
    skipped_chunks: int = 0       # partial clone: chunks left on the remote
    notes: list[str] = field(default_factory=list)


def _missing(src: ObjectStore, heads: list[str], have: set[str]) -> list[str]:
    """Commits reachable from `heads` that are not in `have`, PARENTS FIRST."""
    anc = Ancestry(src)
    order: list[str] = []
    seen: set[str] = set()
    for head in heads:
        stack: list[tuple[str, bool]] = [(head, False)]
        while stack:
            c, expanded = stack.pop()
            if c in have or (c in seen and not expanded):
                continue
            if expanded:
                order.append(c)
                continue
            seen.add(c)
            stack.append((c, True))
            stack.extend((p, False) for p in anc.parents(c) if p not in have and p not in seen)
    return order


def _here(store: ObjectStore, h: str) -> bool:
    """Really stored HERE (a partial clone's lazy store would also say yes for remote objects)."""
    return getattr(store, "local", store).exists(h)


def _copy(src: ObjectStore, dst: ObjectStore, h: str, kind: ObjectKind, t: Transfer) -> bytes:
    payload = src.get(h, kind)                       # verified at the source
    if not _here(dst, h):
        r = dst.put(kind, payload)                    # hashed again at the destination
        if r.hash != h:                               # pragma: no cover - impossible unless a store lies
            raise RepositoryError(f"object {h} changed in transit")
        if r.created:
            t.objects += 1
            t.bytes += r.stored_bytes
    return payload


def _copy_commits(src: ObjectStore, dst: ObjectStore, commits: list[str], t: Transfer,
                  *, chunks: bool = True) -> list[tuple[str, Commit]]:
    out = []
    done_chunks: set[str] = set()
    for c in commits:
        commit = decode_commit(_copy(src, dst, c, ObjectKind.COMMIT, t))
        manifest = decode_manifest(_copy(src, dst, commit.manifest, ObjectKind.MANIFEST, t))
        _copy(src, dst, manifest.schema, ObjectKind.SCHEMA, t)
        for entry in manifest.tables.values():
            for ref in entry.chunks:
                if ref.hash in done_chunks:
                    continue
                done_chunks.add(ref.hash)
                if not chunks:
                    t.skipped_chunks += not _here(dst, ref.hash)
                elif not _here(dst, ref.hash):
                    _copy(src, dst, ref.hash, ObjectKind.CHUNK, t)
        out.append((c, commit))
        t.commits += 1
    return out


def _objects_of(store: ObjectStore, commits: list[str]) -> list[str]:
    out = []
    for c in commits:
        commit = decode_commit(store.get(c, ObjectKind.COMMIT))
        manifest = decode_manifest(store.get(commit.manifest, ObjectKind.MANIFEST))
        out += [c, commit.manifest, manifest.schema, *manifest.chunk_hashes()]
    return out


# -- push / fetch ------------------------------------------------------------------------------

def push(repo: Repository, remote_name: str, branch: str, *, _before_move=None) -> Transfer:
    head = repo.head(branch)
    if head is None:
        raise RepositoryError(f"branch {branch!r} has no commits to push")
    r = remote(repo, remote_name)
    info = r.info(create_like=repo)
    there = r.meta.branch_head(info.id, branch)
    t = Transfer()
    if there == head:
        t.notes.append(f"{remote_name}/{branch} is up to date")
        repo.meta.set_remote_ref(repo.id, remote_name, branch, head)
        return t
    if there is not None and there not in Ancestry(repo.store).ancestors(head):
        raise RepositoryError(f"{remote_name}/{branch} has commits this branch does not have ({there[:12]}); "
                              f"fetch and merge them first. Nothing was pushed.")
    todo = _missing(repo.store, [head], r.meta.commit_ids(info.id))
    if hasattr(r.store, "prime"):                                   # a server: ask once what it already has
        r.store.prime(_objects_of(repo.store, todo))
    commits = _copy_commits(repo.store, r.store, todo, t)          # 1. objects
    r.meta.register_commits(info.id, commits)                       # 2. commit rows (no branch moves yet)
    if _before_move is not None:
        _before_move()                                              # test hook: an interruption here
    r.meta.move_branch(info.id, branch, there, head)                # 3. LAST: the branch, as a fast-forward
    repo.meta.set_remote_ref(repo.id, remote_name, branch, head)
    return t


def fetch(repo: Repository, remote_name: str, *, partial: bool = False) -> Transfer:
    r = remote(repo, remote_name)
    info = r.info()
    heads = r.meta.branches(info.id)
    t = Transfer()
    todo = _missing(r.store, sorted(set(heads.values())), repo.meta.commit_ids(repo.id))
    commits = _copy_commits(r.store, repo.store, todo, t, chunks=not partial)
    repo.meta.register_commits(repo.id, commits)
    repo.meta.set_remote_refs(repo.id, remote_name, heads)
    return t


def clone(meta: MetadataStore, store: ObjectStore, name: str, store_uri: str, remote_store_uri: str,
          remote_dsn: str, remote_repo: str, *, partial: bool = False, branch: str = "main",
          encrypted: bool = False) -> tuple[Repository, Transfer]:
    """A new local repository `name` holding a copy of the remote one, with local branch `branch`
    at origin/`branch`.  The caller checks it out (worktrees.Workspace.checkout) to get a database.
    With `partial`, `store` must be a LazyObjectStore over the remote store."""
    meta.migrate()
    from pgv.storage.http import is_http, split
    if is_http(remote_store_uri):
        remote_repo = split(remote_store_uri)[1]
    r = _side("origin", remote_store_uri, remote_dsn, remote_repo, encrypted)
    rinfo = r.info()                                   # checks the key before anything is created here
    if hasattr(store, "remote"):                       # a partial clone reads missing chunks from the remote,
        store.remote = r.store                         # decrypting them if it is encrypted
    info = meta.create_repository(name, store_uri, rinfo.schema_name)
    repo = Repository(meta, store, info)
    add_remote(repo, "origin", remote_store_uri, remote_dsn, remote_repo, encrypted=encrypted)
    t = fetch(repo, "origin", partial=partial)
    head = repo.meta.remote_refs(repo.id).get(f"origin/{branch}")
    if head is None:
        raise RepositoryError(f"the remote has no branch {branch!r}")
    meta.create_branch(repo.id, branch, head)
    return repo, t
