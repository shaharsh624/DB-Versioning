"""Browsing a repository through the API (Phase 5c, decisions 63, 64).

Row values are filtered HERE, on the server (decision 64): a reader without `view_data` learns which
tables changed, how many rows, which COLUMNS changed and the changed records' identities (their
record UUIDs), but never a value and never a key (a key can itself be data, an e-mail for example).
History, commit messages and schema changes are visible to every reader.

Every commit or branch named in a request must belong to the repository (all repositories share one
object store, 5b): a commit of another repository is "not found" here.
"""
from __future__ import annotations

import heapq

from fastapi import APIRouter, Depends, HTTPException, Request

from pgv.core.ancestry import Ancestry
from pgv.core.diff import DEFAULT_DIFF_ROW_LIMIT, commit_side, diff, diff_to_json
from pgv.core.manifest import decode_commit
from pgv.core.restorer import load_commit
from pgv.core.verify import verify_commit
from pgv.errors import DiffTooLargeError
from pgv.server.accounts import User
from pgv.storage.object_store import ObjectKind, is_object_hash

MAX_ROWS = 1000


diff_json = diff_to_json


def router(app) -> APIRouter:
    st = app.state.pgv
    meta, store = st.meta, st.store
    user_required = app.state.user_required
    require = app.state.require_repo
    r = APIRouter(prefix="/api/v1/repos/{repo}")

    def resolve(repo: str, ref: str) -> str:
        """A branch or a commit OF THIS REPOSITORY."""
        info = meta.get_repository(repo)
        head = meta.branch_head(info.id, ref)
        if head is not None:
            return head
        if is_object_hash(ref):
            with meta._connect() as c:
                if c.execute("SELECT 1 FROM pgv_meta.commits WHERE repository_id = %s AND commit_id = %s",
                             (info.id, ref)).fetchone():
                    return ref
        raise HTTPException(404, f"no branch or commit {ref!r} in {repo}")

    def commit_json(cid: str) -> dict:
        c = decode_commit(store.get(cid, ObjectKind.COMMIT))
        return {"id": cid, "parents": list(c.parents), "message": c.message, "author": c.author,
                "time": c.time.isoformat(), "pg_major": c.pg_major}

    @r.get("/log")
    def log(repo: str, request: Request, ref: str = "main", limit: int = 50, who: User = Depends(user_required)):
        require(who, repo, "read", request)
        head = resolve(repo, ref)
        limit = min(max(limit, 1), 500)
        out, seen = [], {head}
        heap = [(-decode_commit(store.get(head, ObjectKind.COMMIT)).time.timestamp(), head)]
        while heap and len(out) < limit:                 # newest first, every ancestor once
            _, cid = heapq.heappop(heap)
            cj = commit_json(cid)
            out.append(cj)
            for p in cj["parents"]:
                if p not in seen:
                    seen.add(p)
                    heapq.heappush(heap, (-decode_commit(store.get(p, ObjectKind.COMMIT)).time.timestamp(), p))
        return out

    @r.get("/commits/{ref}")
    def commit(repo: str, ref: str, request: Request, who: User = Depends(user_required)):
        require(who, repo, "read", request)
        cid = resolve(repo, ref)
        loaded = load_commit(store, cid)
        out = commit_json(cid)
        out["tables"] = {n: {"rows": t.rows, "chunks": len(t.chunks), "key": list(t.pk)}
                         for n, t in loaded.manifest.tables.items()}
        out["objects"] = sorted(f"{o.kind}:{o.name}" for o in loaded.schema.objects.values())
        return out

    @r.get("/diff")
    def diff_(repo: str, old: str, new: str, request: Request, limit: int = DEFAULT_DIFF_ROW_LIMIT,
              who: User = Depends(user_required)):
        g = require(who, repo, "read", request)
        a, b = resolve(repo, old), resolve(repo, new)
        try:
            d = diff(commit_side(store, a), commit_side(store, b), limit=min(max(limit, 1), MAX_ROWS))
        except DiffTooLargeError as exc:
            raise HTTPException(413, str(exc)) from None
        return diff_json(d, g.view_data)

    @r.get("/compare")
    def compare(repo: str, base: str, head: str, request: Request, who: User = Depends(user_required)):
        g = require(who, repo, "read", request)
        a, b = resolve(repo, base), resolve(repo, head)
        anc = Ancestry(store)
        mb = anc.merge_base(a, b)
        ahead = len(anc.ancestors(b) - anc.ancestors(a))
        behind = len(anc.ancestors(a) - anc.ancestors(b))
        out = {"base": a, "head": b, "merge_base": mb, "ahead": ahead, "behind": behind, "diff": None}
        if mb is not None:
            try:
                out["diff"] = diff_json(diff(commit_side(store, mb), commit_side(store, b), limit=MAX_ROWS),
                                        g.view_data)
            except DiffTooLargeError as exc:
                out["diff_error"] = str(exc)
        return out

    @r.get("/merge-check")
    def merge_check(repo: str, source: str, target: str, request: Request, who: User = Depends(user_required)):
        """Would SOURCE merge cleanly into TARGET?  The real merge, dry run (with the scratch database when the
        server has one, so constraint conflicts are found too); nothing is published.  For CI (decision 67)."""
        g = require(who, repo, "read", request)
        s, t = resolve(repo, source), resolve(repo, target)
        anc = Ancestry(store)
        out = {"source": s, "target": t, "kind": None, "conflicts": [], "changes": None,
               "constraints_checked": bool(st.cfg.scratch_dsn)}
        if anc.is_ancestor(s, t):
            out["kind"] = "up to date"
            return out
        base = anc.merge_base(t, s)
        if anc.is_ancestor(t, s):
            out["kind"] = "fast-forward"
        else:
            from pgv.core.repository import Repository
            from pgv.core.schema_merge import merge_schemas
            from pgv.core.worktrees import Workspace
            from pgv.merge.merger import merge_heads
            from pgv.merge.three_way import plan_merge
            rp = Repository(meta, store, meta.get_repository(repo))
            if st.cfg.scratch_dsn:
                found = merge_heads(rp, Workspace(rp, st.cfg.scratch_dsn), target, t, s, source_label=source,
                                    author="pgv ci", dry_run=True).conflicts
            else:
                b, o, th = (commit_side(store, h) for h in (base, t, s))
                merged, found = merge_schemas(b.schema, o.schema, th.schema)
                if not found:
                    found = plan_merge(b, o, th, merged).conflicts
            out["kind"] = "conflicts" if found else "merge"
            for c in found:
                item = {"kind": getattr(c, "kind", None) or getattr(c, "what", None),
                        "table": getattr(c, "table", None) or getattr(c, "name", None),
                        "record": str(c.record) if getattr(c, "record", None) else None,
                        "columns": list(getattr(c, "columns", ()) or ())}
                if g.view_data:
                    item["detail"] = str(c)
                out["conflicts"].append(item)
        try:
            d = diff(commit_side(store, base), commit_side(store, s), limit=MAX_ROWS, stat=True)
            out["changes"] = {"schema": len(d.schema), "tables": {n: {"added": len(x.added), "removed": len(x.removed),
                                                                       "changed": len(x.changed)}
                                                                   for n, x in d.tables.items()}}
        except DiffTooLargeError:
            out["changes"] = None
        return out

    @r.get("/verify/{ref}")
    def verify(repo: str, ref: str, request: Request, who: User = Depends(user_required)):
        require(who, repo, "read", request)
        rep = verify_commit(store, resolve(repo, ref))
        return {"ok": rep.ok, "problems": rep.problems, "chunks_checked": rep.chunks_checked,
                "rows_checked": rep.rows_checked}

    return r
