"""Push, fetch and clone through the server (Phase 5b, decision 62).

The server is the only writer of its store and metadata, and it trusts nothing a client sends:
  * an uploaded object is hashed again; it is stored only under the name its content gives;
  * a commit is recorded only when its commit object, manifest, schema and EVERY chunk are present
    in the server's store and its parents are known (never an incomplete commit);
  * a branch moves only as a fast-forward checked on the server's own history, only for writers, and
    never on a protected branch (those change through merge requests, 5d).
Reading chunks (they hold row values) needs the `view_data` permission (decision 64); commits,
manifests and schemas need `read`.  Objects are addressed by the SHA-256 of their content: knowing a
name means having seen it in a manifest of a repository you can read, or having the content.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from pgv.core.ancestry import Ancestry
from pgv.core.manifest import decode_commit, decode_manifest
from pgv.errors import ObjectCorruptError, ObjectNotFoundError, PgvError
from pgv.server.accounts import User
from pgv.storage.object_store import ObjectKind, is_object_hash

MAX_OBJECT_BYTES = 256 * 1024 * 1024
MAX_BATCH = 10_000


class Hashes(BaseModel):
    hashes: list[str] = Field(max_length=MAX_BATCH)


class Register(BaseModel):
    commits: list[str] = Field(max_length=MAX_BATCH)      # parents first


class Move(BaseModel):
    expected: str | None
    new: str


class Protection(BaseModel):
    required_approvals: int = Field(default=0, ge=0, le=10)


def _kind(kind: str) -> ObjectKind:
    try:
        return ObjectKind(kind)
    except ValueError:
        raise HTTPException(404, "unknown object kind") from None


def _hash(h: str) -> str:
    if not is_object_hash(h):
        raise HTTPException(404, "not an object name")
    return h


def protected(meta, repo_id, branch: str) -> int | None:
    """Required approvals if `branch` is protected, else None."""
    with meta._connect() as c:
        row = c.execute("SELECT required_approvals FROM pgv_meta.branch_protection WHERE repository_id = %s "
                        "AND branch = %s", (repo_id, branch)).fetchone()
    return row[0] if row else None


def router(app) -> APIRouter:
    st = app.state.pgv
    meta, accounts, store = st.meta, st.accounts, st.store
    user_required = app.state.user_required
    require = app.state.require_repo
    r = APIRouter(prefix="/api/v1/repos/{repo}")

    def addr(request: Request) -> str | None:
        return request.client.host if request.client else None

    @r.get("/info")
    def info(repo: str, request: Request, who: User = Depends(user_required)):
        g = require(who, repo, "read", request)
        i = meta.get_repository(repo)
        return {"name": i.name, "schema": i.schema_name, "role": g.role, "view_data": g.view_data}

    @r.get("/refs")
    def refs(repo: str, request: Request, who: User = Depends(user_required)):
        require(who, repo, "read", request)
        i = meta.get_repository(repo)
        with meta._connect() as c:
            prot = dict(c.execute("SELECT branch, required_approvals FROM pgv_meta.branch_protection "
                                  "WHERE repository_id = %s", (i.id,)).fetchall())
        return {"branches": meta.branches(i.id), "protected": prot}

    @r.get("/commit-ids")
    def commit_ids(repo: str, request: Request, who: User = Depends(user_required)):
        require(who, repo, "read", request)
        return sorted(meta.commit_ids(meta.get_repository(repo).id))

    @r.post("/objects/missing")
    def missing(repo: str, body: Hashes, request: Request, who: User = Depends(user_required)):
        require(who, repo, "write", request)
        return [h for h in body.hashes if is_object_hash(h) and not store.exists(h)]

    @r.get("/objects/{kind}/{h}")
    def get_object(repo: str, kind: str, h: str, request: Request, who: User = Depends(user_required)):
        k, h = _kind(kind), _hash(h)
        g = require(who, repo, "read", request)
        if k == ObjectKind.CHUNK and not g.view_data:
            accounts.audit("object.chunk", "denied", user=who, target=repo, remote_addr=addr(request))
            raise HTTPException(403, "reading row data needs the view_data permission")
        try:
            payload = store.get(h, k)                       # verified by its hash
        except ObjectNotFoundError:
            raise HTTPException(404, "no such object") from None
        return Response(payload, media_type="application/octet-stream")

    @r.head("/objects/{kind}/{h}")
    def has_object(repo: str, kind: str, h: str, request: Request, who: User = Depends(user_required)):
        _kind(kind)
        require(who, repo, "read", request)
        return Response(status_code=200 if store.exists(_hash(h)) else 404)

    @r.put("/objects/{kind}/{h}", status_code=201)
    async def put_object(repo: str, kind: str, h: str, request: Request, who: User = Depends(user_required)):
        k, h = _kind(kind), _hash(h)
        require(who, repo, "write", request)
        body = await request.body()
        if len(body) > MAX_OBJECT_BYTES:
            raise HTTPException(413, "object too large")
        result = store.put(k, body)                         # named by ITS content, whatever the URL says
        if result.hash != h:
            raise HTTPException(400, "the object's content does not match its name; nothing was stored under it")
        return {"created": result.created}

    @r.post("/commits")
    def register(repo: str, body: Register, request: Request, who: User = Depends(user_required)):
        require(who, repo, "write", request)
        info_ = meta.get_repository(repo)
        known = meta.commit_ids(info_.id)
        out = []
        for c in body.commits:
            if not is_object_hash(c):
                raise HTTPException(400, "not a commit id")
            try:
                commit = decode_commit(store.get(c, ObjectKind.COMMIT))
                manifest = decode_manifest(store.get(commit.manifest, ObjectKind.MANIFEST))
                store.get(manifest.schema, ObjectKind.SCHEMA)
            except (ObjectNotFoundError, ObjectCorruptError, PgvError) as exc:
                raise HTTPException(400, f"commit {c[:12]} is incomplete or damaged on the server "
                                         f"({type(exc).__name__}); upload its objects first") from None
            absent = [h for h in manifest.chunk_hashes() if not store.exists(h)]
            if absent:
                raise HTTPException(400, f"commit {c[:12]}: {len(absent)} chunk(s) are not uploaded; nothing "
                                         f"was recorded")
            unknown = [p for p in commit.parents if p not in known]
            if unknown:
                raise HTTPException(400, f"commit {c[:12]} has a parent the server does not know; send parents "
                                         f"first")
            known.add(c)
            out.append((c, commit))
        meta.register_commits(info_.id, out)
        accounts.audit("push.commits", "ok", user=who, target=f"{repo}:{len(out)}", remote_addr=addr(request))
        return {"registered": len(out)}

    @r.post("/branches/{branch}")
    def move(repo: str, branch: str, body: Move, request: Request, who: User = Depends(user_required)):
        require(who, repo, "write", request)
        info_ = meta.get_repository(repo)
        if protected(meta, info_.id, branch) is not None:
            accounts.audit("push.branch", "denied", user=who, target=f"{repo}:{branch}", remote_addr=addr(request))
            raise HTTPException(403, f"branch {branch!r} is protected: changes reach it through merge requests")
        if body.new not in meta.commit_ids(info_.id):
            raise HTTPException(400, "unknown commit: register it first")
        if body.expected is not None and body.expected not in Ancestry(store).ancestors(body.new):
            raise HTTPException(409, f"{branch} has commits that {body.new[:12]} does not contain; fetch and merge "
                                     f"first")
        meta.move_branch(info_.id, branch, body.expected, body.new)   # compare-and-swap: BranchMovedError if raced
        accounts.audit("push.branch", "ok", user=who, target=f"{repo}:{branch}:{body.new[:12]}",
                       remote_addr=addr(request))
        return {"ok": True}

    @r.put("/protection/{branch}")
    def protect(repo: str, branch: str, body: Protection, request: Request, who: User = Depends(user_required)):
        require(who, repo, "admin", request)
        info_ = meta.get_repository(repo)
        with meta._connect() as c:
            c.execute("INSERT INTO pgv_meta.branch_protection (repository_id, branch, required_approvals) "
                      "VALUES (%s, %s, %s) ON CONFLICT (repository_id, branch) DO UPDATE "
                      "SET required_approvals = excluded.required_approvals", (info_.id, branch, body.required_approvals))
        accounts.audit("branch.protect", "ok", user=who, target=f"{repo}:{branch}", remote_addr=addr(request))
        return {"ok": True}

    @r.delete("/protection/{branch}")
    def unprotect(repo: str, branch: str, request: Request, who: User = Depends(user_required)):
        require(who, repo, "admin", request)
        info_ = meta.get_repository(repo)
        with meta._connect() as c:
            c.execute("DELETE FROM pgv_meta.branch_protection WHERE repository_id = %s AND branch = %s",
                      (info_.id, branch))
        accounts.audit("branch.unprotect", "ok", user=who, target=f"{repo}:{branch}", remote_addr=addr(request))
        return {"ok": True}

    return r
