"""Merge requests on the team server (Phase 5d, decision 65).

    open      someone with `write` asks to merge branch SOURCE into TARGET;
    preview   the server runs the real merge (plan + scratch database, exactly as `pgv merge`) WITHOUT
              publishing, and records whether it is clean; re-run whenever either branch moved;
    review    comments (anyone who can read) and approvals (writers other than the author; an approval
              counts only for the source head it was given on);
    merge     allowed when the preview is clean AND fresh (both heads unchanged since) and the target
              branch's required approvals are met (default 0, set by branch protection).  The server
              merges with the same engine and publishes TARGET with a compare-and-swap: if someone else
              moved TARGET meanwhile, the merge is refused and the preview must be run again.

Previews and merges run after the HTTP answer (FastAPI background tasks) and record their state on the
request, so the UI polls.  The scratch databases live on the server's `scratch_dsn` PostgreSQL server.
Conflicts are stored without values or keys (they can be data); `GET .../conflicts` recomputes the
details live, with values only for readers who have `view_data`.
"""
from __future__ import annotations

import json

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from pgv.core.ancestry import Ancestry
from pgv.core.diff import commit_side
from pgv.core.repository import Repository
from pgv.core.schema_merge import merge_schemas
from pgv.core.worktrees import Workspace
from pgv.errors import BranchMovedError, PgvError, RepositoryError
from pgv.merge.merger import MergeConflictsError, merge_heads
from pgv.merge.three_way import RESOLVABLE, Resolution, ResolutionError, plan_merge
from pgv.server.accounts import User, at_least
from pgv.server.transfer import protected


class NewMR(BaseModel):
    source: str = Field(min_length=1, max_length=200)
    target: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=20000)


class SetResolution(BaseModel):
    table: str = Field(min_length=1, max_length=200)
    record: str = Field(min_length=1, max_length=64)
    choice: str
    values: dict[str, str | None] | None = None


class DropResolution(BaseModel):
    table: str
    record: str


class NewComment(BaseModel):
    body: str = Field(min_length=1, max_length=20000)


def _conflict_shape(c) -> dict:
    """What may be stored and shown to every reader: no detail text, no keys, no values."""
    kind = getattr(c, "kind", None) or getattr(c, "what", "conflict")
    return {"kind": kind, "table": getattr(c, "table", None)
            or getattr(c, "name", None), "record": str(c.record) if getattr(c, "record", None) else None,
            "columns": list(getattr(c, "columns", ()) or ()), "choices": list(RESOLVABLE.get(kind, ()))}


def router(app) -> APIRouter:
    st = app.state.pgv
    meta, accounts, store, cfg = st.meta, st.accounts, st.store, st.cfg
    user_required = app.state.user_required
    require = app.state.require_repo
    r = APIRouter(prefix="/api/v1/repos/{repo}/merge-requests")

    def addr(request: Request) -> str | None:
        return request.client.host if request.client else None

    def resolutions_of(mr_id: int) -> dict:
        with meta._connect() as c:
            rows = c.execute("SELECT table_name, record, choice, sealed_values FROM pgv_meta.mr_resolutions "
                             "WHERE mr_id = %s", (mr_id,)).fetchall()
        return {(t, r): Resolution(ch, st.sealer.unseal(v) if v else None) for t, r, ch, v in rows}

    def repository(repo: str) -> Repository:
        return Repository(meta, store, meta.get_repository(repo))

    def scratch_ws(repo: Repository) -> Workspace:
        if not cfg.scratch_dsn:
            raise RepositoryError("this server has no scratch_dsn configured: merge previews need a PostgreSQL "
                                  "server where they may create scratch databases")
        return Workspace(repo, cfg.scratch_dsn)

    def row(repo: str, mr_id: int):
        with meta._connect() as c:
            found = c.execute("""
                SELECT m.id, m.source, m.target, m.title, m.description, u.username, m.state, m.created_at,
                       m.merged_commit, m.preview_status, m.preview_source, m.preview_target, m.preview_conflicts,
                       m.preview_error, m.merge_status, m.merge_error, m.author_id
                FROM pgv_meta.merge_requests m JOIN pgv_meta.repositories r ON r.id = m.repository_id
                JOIN pgv_meta.users u ON u.id = m.author_id
                WHERE r.name = %s AND m.id = %s""", (repo, mr_id)).fetchone()
        if found is None:
            raise HTTPException(404, "no such merge request")
        keys = ("id", "source", "target", "title", "description", "author", "state", "created_at", "merged_commit",
                "preview_status", "preview_source", "preview_target", "preview_conflicts", "preview_error",
                "merge_status", "merge_error", "author_id")
        return dict(zip(keys, found))

    def update(mr_id: int, **fields) -> None:
        sets = ", ".join(f"{k} = %s" for k in fields)
        vals = [json.dumps(v) if k == "preview_conflicts" and v is not None else v for k, v in fields.items()]
        with meta._connect() as c:
            c.execute(f"UPDATE pgv_meta.merge_requests SET {sets} WHERE id = %s", (*vals, mr_id))

    def heads(repo: str, mr: dict) -> tuple[str | None, str | None]:
        branches = meta.branches(meta.get_repository(repo).id)
        return branches.get(mr["source"]), branches.get(mr["target"])

    def status(repo: str, mr: dict, viewer: User) -> dict:
        source_head, target_head = heads(repo, mr)
        fresh = (mr["preview_source"] == source_head and mr["preview_target"] == target_head
                 and mr["preview_status"] in ("clean", "conflicts"))
        info = meta.get_repository(repo)
        required = protected(meta, info.id, mr["target"]) or 0
        with meta._connect() as c:
            approvals = [{"username": u, "at": a.isoformat(), "current": h == source_head}
                         for u, a, h in c.execute("""
                SELECT u.username, a.at, a.source_head FROM pgv_meta.mr_approvals a
                JOIN pgv_meta.users u ON u.id = a.user_id WHERE a.mr_id = %s ORDER BY a.at""", (mr["id"],))]
            comments = [{"username": u, "at": a.isoformat(), "body": b} for u, a, b in c.execute("""
                SELECT u.username, c.at, c.body FROM pgv_meta.mr_comments c
                JOIN pgv_meta.users u ON u.id = c.user_id WHERE c.mr_id = %s ORDER BY c.id""", (mr["id"],))]
        counted = sum(1 for a in approvals if a["current"] and a["username"] != mr["author"])
        blockers = []
        if mr["state"] != "open":
            blockers.append(f"the request is {mr['state']}")
        if source_head is None or target_head is None:
            blockers.append("a branch no longer exists")
        if not fresh:
            blockers.append("the preview is missing or out of date (a branch moved): run it again")
        elif mr["preview_status"] == "conflicts":
            blockers.append("the preview has conflicts")
        if counted < required:
            blockers.append(f"{required} approval(s) needed, {counted} given on the current head")
        return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in mr.items() if k != "author_id"} | {
            "source_head": source_head, "target_head": target_head, "fresh": fresh,
            "required_approvals": required, "approvals": approvals, "comments": comments,
            "can_merge": not blockers, "blockers": blockers}

    # -- background work -------------------------------------------------------------------------
    def run_preview(repo: str, mr_id: int, source_head: str, target_head: str) -> None:
        mr = row(repo, mr_id)
        rp = repository(repo)
        try:
            if Ancestry(store).is_ancestor(source_head, target_head):
                update(mr_id, preview_status="clean", preview_conflicts=[], preview_error=None)    # nothing to merge
            elif Ancestry(store).is_ancestor(target_head, source_head):
                update(mr_id, preview_status="clean", preview_conflicts=[], preview_error=None)    # fast-forward
            else:
                res = merge_heads(rp, scratch_ws(rp), mr["target"], target_head, source_head,
                                  source_label=mr["source"], author="pgv server", dry_run=True,
                                  resolutions=resolutions_of(mr_id))
                shapes = [_conflict_shape(c) for c in res.conflicts]
                update(mr_id, preview_status="conflicts" if shapes else "clean", preview_conflicts=shapes,
                       preview_error=None)
        except (PgvError, OSError) as exc:
            update(mr_id, preview_status="failed", preview_error=type(exc).__name__ + ": " + str(exc)[:500])

    def run_merge(repo: str, mr_id: int, username: str, source_head: str, target_head: str) -> None:
        mr = row(repo, mr_id)
        rp = repository(repo)
        info = meta.get_repository(repo)
        try:
            if Ancestry(store).is_ancestor(target_head, source_head):            # fast-forward
                meta.move_branch(info.id, mr["target"], target_head, source_head)
                merged = source_head
            else:
                res = merge_heads(rp, scratch_ws(rp), mr["target"], target_head, source_head,
                                  source_label=mr["source"], author=username, resolutions=resolutions_of(mr_id),
                                  message=f"Merge request #{mr_id}: {mr['title']}\n\nMerge {mr['source']} into "
                                          f"{mr['target']}")
                merged = res.commit
            update(mr_id, state="merged", merged_commit=merged, merge_status=None, merge_error=None)
            accounts.audit("mr.merge", "ok", username=username, target=f"{repo}#{mr_id}")
        except BranchMovedError:
            update(mr_id, merge_status="failed", merge_error="the target branch moved during the merge; run the "
                                                             "preview again", preview_status=None)
        except MergeConflictsError as exc:
            update(mr_id, merge_status="failed", merge_error=f"{len(exc.conflicts)} conflict(s)", preview_status=None)
        except (PgvError, OSError) as exc:
            update(mr_id, merge_status="failed", merge_error=type(exc).__name__ + ": " + str(exc)[:500])

    def start_preview(repo: str, mr: dict, tasks: BackgroundTasks) -> None:
        source_head, target_head = heads(repo, mr)
        if source_head is None or target_head is None:
            raise HTTPException(400, "both branches must exist on the server")
        update(mr["id"], preview_status="running", preview_source=source_head, preview_target=target_head,
               preview_conflicts=None, preview_error=None)
        tasks.add_task(run_preview, repo, mr["id"], source_head, target_head)

    # -- routes ----------------------------------------------------------------------------------
    @r.post("", status_code=201)
    def open_mr(repo: str, body: NewMR, tasks: BackgroundTasks, request: Request, who: User = Depends(user_required)):
        require(who, repo, "write", request)
        info = meta.get_repository(repo)
        branches = meta.branches(info.id)
        if body.source not in branches or body.target not in branches:
            raise HTTPException(400, "both branches must exist on the server (push them first)")
        if body.source == body.target:
            raise HTTPException(400, "a branch cannot be merged into itself")
        with meta._connect() as c:
            (mr_id,) = c.execute("INSERT INTO pgv_meta.merge_requests (repository_id, source, target, title, description, "
                                 "author_id) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                                 (info.id, body.source, body.target, body.title, body.description, who.id)).fetchone()
        accounts.audit("mr.open", "ok", user=who, target=f"{repo}#{mr_id}", remote_addr=addr(request))
        start_preview(repo, row(repo, mr_id), tasks)
        return {"id": mr_id}

    @r.get("")
    def list_mrs(repo: str, request: Request, state: str = "open", who: User = Depends(user_required)):
        require(who, repo, "read", request)
        with meta._connect() as c:
            return [{"id": i, "title": t, "source": s, "target": tg, "author": u, "state": stt,
                     "created_at": cr.isoformat(), "preview_status": ps}
                    for i, t, s, tg, u, stt, cr, ps in c.execute("""
                SELECT m.id, m.title, m.source, m.target, u.username, m.state, m.created_at, m.preview_status
                FROM pgv_meta.merge_requests m JOIN pgv_meta.repositories r ON r.id = m.repository_id
                JOIN pgv_meta.users u ON u.id = m.author_id
                WHERE r.name = %s AND (%s = 'all' OR m.state = %s) ORDER BY m.id DESC""", (repo, state, state))]

    @r.get("/{mr_id}")
    def get_mr(repo: str, mr_id: int, request: Request, who: User = Depends(user_required)):
        require(who, repo, "read", request)
        return status(repo, row(repo, mr_id), who)

    @r.get("/{mr_id}/conflicts")
    def conflicts(repo: str, mr_id: int, request: Request, who: User = Depends(user_required)):
        """The schema and row conflicts of the merge as it would run NOW, with details only for view_data.
        (Constraint conflicts are found by the preview's scratch database and appear there.)"""
        g = require(who, repo, "read", request)
        mr = row(repo, mr_id)
        source_head, target_head = heads(repo, mr)
        base = Ancestry(store).merge_base(target_head, source_head)
        b, o, t = (commit_side(store, h) for h in (base, target_head, source_head))
        merged, schema_conflicts = merge_schemas(b.schema, o.schema, t.schema)
        error = None
        try:                                              # what remains once the stored resolutions are applied
            found = schema_conflicts if schema_conflicts else plan_merge(b, o, t, merged,
                                                                         resolutions=resolutions_of(mr_id)).conflicts
        except ResolutionError as exc:
            found, error = (schema_conflicts or plan_merge(b, o, t, merged).conflicts), str(exc)
        out = []
        for c in found:
            item = _conflict_shape(c)
            if g.view_data:
                item["detail"] = str(c)
            out.append(item)
        return {"view_data": g.view_data, "conflicts": out, "source_head": source_head, "target_head": target_head,
                "resolution_error": error}

    @r.get("/{mr_id}/resolutions")
    def list_resolutions(repo: str, mr_id: int, request: Request, who: User = Depends(user_required)):
        g = require(who, repo, "read", request)
        row(repo, mr_id)
        with meta._connect() as c:
            rows = c.execute("""
                SELECT r.table_name, r.record, r.choice, r.sealed_values, u.username, r.at
                FROM pgv_meta.mr_resolutions r JOIN pgv_meta.users u ON u.id = r.user_id
                WHERE r.mr_id = %s ORDER BY r.table_name, r.record""", (mr_id,)).fetchall()
        return [{"table": t, "record": rec, "choice": ch, "by": u, "at": at.isoformat(),
                 **({"values": st.sealer.unseal(v) if v else None} if g.view_data else {})}
                for t, rec, ch, v, u, at in rows]

    @r.put("/{mr_id}/resolutions")
    def set_resolution(repo: str, mr_id: int, body: SetResolution, request: Request,
                       who: User = Depends(user_required)):
        g = require(who, repo, "write", request)
        mr = row(repo, mr_id)
        if mr["state"] != "open":
            raise HTTPException(400, f"the request is {mr['state']}")
        if body.choice not in ("ours", "theirs", "edit", "drop", "restore"):
            raise HTTPException(400, "choice must be ours, theirs, edit, drop or restore")
        if (body.choice == "edit") != (body.values is not None):
            raise HTTPException(400, "values go with the edit choice, and only with it")
        if body.values is not None and not g.view_data:
            raise HTTPException(403, "typing row values needs the view_data permission")
        with meta._connect() as c:
            c.execute("""
                INSERT INTO pgv_meta.mr_resolutions (mr_id, table_name, record, choice, sealed_values, user_id)
                VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (mr_id, table_name, record) DO UPDATE
                SET choice = excluded.choice, sealed_values = excluded.sealed_values, user_id = excluded.user_id,
                    at = now()""", (mr_id, body.table, body.record, body.choice,
                                    st.sealer.seal(body.values) if body.values is not None else None, who.id))
        update(mr_id, preview_status=None)                # the preview no longer describes this merge
        accounts.audit("mr.resolve", "ok", user=who, target=f"{repo}#{mr_id}:{body.table}:{body.choice}",
                       remote_addr=addr(request))
        return {"ok": True}

    @r.delete("/{mr_id}/resolutions")
    def drop_resolution(repo: str, mr_id: int, body: DropResolution, request: Request,
                        who: User = Depends(user_required)):
        require(who, repo, "write", request)
        row(repo, mr_id)
        with meta._connect() as c:
            c.execute("DELETE FROM pgv_meta.mr_resolutions WHERE mr_id = %s AND table_name = %s AND record = %s",
                      (mr_id, body.table, body.record))
        update(mr_id, preview_status=None)
        return {"ok": True}

    @r.post("/{mr_id}/preview", status_code=202)
    def preview(repo: str, mr_id: int, tasks: BackgroundTasks, request: Request, who: User = Depends(user_required)):
        require(who, repo, "write", request)
        mr = row(repo, mr_id)
        if mr["state"] != "open":
            raise HTTPException(400, f"the request is {mr['state']}")
        start_preview(repo, mr, tasks)
        return {"ok": True}

    @r.post("/{mr_id}/comments", status_code=201)
    def comment(repo: str, mr_id: int, body: NewComment, request: Request, who: User = Depends(user_required)):
        require(who, repo, "read", request)
        row(repo, mr_id)
        with meta._connect() as c:
            c.execute("INSERT INTO pgv_meta.mr_comments (mr_id, user_id, body) VALUES (%s, %s, %s)",
                      (mr_id, who.id, body.body))
        accounts.audit("mr.comment", "ok", user=who, target=f"{repo}#{mr_id}", remote_addr=addr(request))
        return {"ok": True}

    @r.post("/{mr_id}/approve")
    def approve(repo: str, mr_id: int, request: Request, who: User = Depends(user_required)):
        require(who, repo, "write", request)
        mr = row(repo, mr_id)
        if mr["author_id"] == who.id:
            raise HTTPException(403, "the author of a merge request cannot approve it")
        source_head, _ = heads(repo, mr)
        with meta._connect() as c:
            c.execute("INSERT INTO pgv_meta.mr_approvals (mr_id, user_id, source_head) VALUES (%s, %s, %s) "
                      "ON CONFLICT DO NOTHING", (mr_id, who.id, source_head))
        accounts.audit("mr.approve", "ok", user=who, target=f"{repo}#{mr_id}", remote_addr=addr(request))
        return {"ok": True}

    @r.post("/{mr_id}/merge", status_code=202)
    def merge(repo: str, mr_id: int, tasks: BackgroundTasks, request: Request, who: User = Depends(user_required)):
        require(who, repo, "write", request)
        mr = row(repo, mr_id)
        s = status(repo, mr, who)
        if not s["can_merge"]:
            accounts.audit("mr.merge", "denied", user=who, target=f"{repo}#{mr_id}", remote_addr=addr(request))
            raise HTTPException(409, "cannot merge yet: " + "; ".join(s["blockers"]))
        update(mr_id, merge_status="running", merge_error=None)
        tasks.add_task(run_merge, repo, mr_id, who.username, s["source_head"], s["target_head"])
        return {"ok": True}

    @r.post("/{mr_id}/close")
    def close(repo: str, mr_id: int, request: Request, who: User = Depends(user_required)):
        g = require(who, repo, "read", request)
        mr = row(repo, mr_id)
        if mr["author_id"] != who.id and not at_least(g.role, "admin"):
            raise HTTPException(403, "only the author or a repository admin can close a merge request")
        if mr["state"] != "open":
            raise HTTPException(400, f"the request is {mr['state']}")
        update(mr_id, state="closed")
        accounts.audit("mr.close", "ok", user=who, target=f"{repo}#{mr_id}", remote_addr=addr(request))
        return {"ok": True}

    return r

