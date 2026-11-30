"""The team server's HTTP API (Phase 5a; later parts add remotes, browsing, merge requests).

Authentication (decision 60), two ways:
  * `Authorization: Bearer pgvt_...`  an API token (CLI, CI, scripts);
  * a session cookie `pgv_session` (the web UI), HttpOnly and SameSite=Lax, Secure under TLS.  Every
    request that CHANGES something with a cookie must also carry `X-CSRF-Token` (the value returned at
    login): another web site can make your browser send the cookie, but cannot read the token.
Errors are JSON `{"error": "..."}`; messages never contain secrets or row values.
"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from pgv.core.metadata import MetadataStore
from pgv.errors import PgvError, RepositoryError
from pgv.server.accounts import LOGIN_FAILURE_LIMIT, Accounts, User, at_least
from pgv.server.config import KEY_ENV, KEY_FILE_ENV, ServerConfig

SESSION_COOKIE = "pgv_session"
API = "/api/v1"
_SAFE = ("GET", "HEAD", "OPTIONS")


@dataclass
class ServerState:
    cfg: ServerConfig
    meta: MetadataStore
    accounts: Accounts
    store: object                         # the server's object store (encrypted at rest, decision 61)
    sealer: object = None                 # seals row values kept in the metadata database (5e)


class Sealer:
    """Seals small JSON values (a resolution's edited values) with the server's key before they go into
    the metadata database: AES-256-GCM, random nonce, a key derived for this purpose only.  Without
    at-rest encryption (encrypt_at_rest = false) the values are stored as they are, as is everything else."""

    def __init__(self, master: bytes | None) -> None:
        self.aead = None
        if master is not None:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            from pgv.storage.encrypted import _derive
            self.aead = AESGCM(_derive(master, b"metadata values"))

    def seal(self, value) -> str:
        import base64
        import json
        import os
        raw = json.dumps(value).encode("utf-8")
        if self.aead is None:
            return "p1:" + raw.decode("utf-8")
        nonce = os.urandom(12)
        return "e1:" + base64.b64encode(nonce + self.aead.encrypt(nonce, raw, b"pgv metadata value")).decode("ascii")

    def unseal(self, text: str):
        import base64
        import json
        if text.startswith("p1:"):
            return json.loads(text[3:])
        data = base64.b64decode(text[3:])
        return json.loads(self.aead.decrypt(data[:12], data[12:], b"pgv metadata value"))


def open_server_store(cfg: ServerConfig, accounts: Accounts):
    """(object store, master key): the store wrapped in the server's own encryption (decision 61); a wrong
    key is refused at start-up, before anything is read or written."""
    from pgv.core.remote import open_store
    raw = open_store(cfg.store)
    if not cfg.encrypt_at_rest:
        return raw, None
    from pgv.storage.encrypted import EncryptedStore, key_check_value, load_master_key
    key = load_master_key(KEY_FILE_ENV, KEY_ENV)
    check = key_check_value(key)
    known = accounts.setting("encryption_check")
    if known is None:
        accounts.set_setting("encryption_check", check)
    elif known != check:
        raise RepositoryError("the server encryption key does not match the one this server's data was written with")
    return EncryptedStore(raw, key), key


class Login(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=1024)


class NewToken(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    expires_days: int | None = Field(default=None, ge=1, le=3650)


class NewUser(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=1024)
    is_admin: bool = False


class UserChange(BaseModel):
    disabled: bool | None = None
    password: str | None = Field(default=None, max_length=1024)
    is_admin: bool | None = None


class NewRepo(BaseModel):
    name: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$")
    schema_name: str = Field(default="public", min_length=1, max_length=63)


class Permission(BaseModel):
    role: str
    view_data: bool = False


def create_app(cfg: ServerConfig) -> FastAPI:
    meta = MetadataStore(cfg.metadata_dsn)
    meta.migrate()
    accounts = Accounts(meta)
    store, master = open_server_store(cfg, accounts)
    state = ServerState(cfg, meta, accounts, store, Sealer(master))
    app = FastAPI(title="pgv server", version="1", docs_url=f"{API}/docs", openapi_url=f"{API}/openapi.json",
                  redoc_url=None)
    app.state.pgv = state

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith(API):
            response.headers["Cache-Control"] = "no-store"
        else:                                     # the web UI: only its own scripts, no framing
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        return response

    @app.exception_handler(PgvError)
    async def pgv_error(request: Request, exc: PgvError):
        from pgv.errors import BranchMovedError
        return JSONResponse({"error": str(exc)}, status_code=409 if isinstance(exc, BranchMovedError) else 400)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code, headers=exc.headers)

    def client(request: Request) -> str | None:
        return request.client.host if request.client else None

    # -- who is calling ------------------------------------------------------------------------
    def principal(request: Request) -> User | None:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            user = accounts.user_for_token(auth[7:].strip())
            if user is None:
                raise HTTPException(401, "invalid, expired or revoked token", {"WWW-Authenticate": "Bearer"})
            return user
        cookie = request.cookies.get(SESSION_COOKIE)
        if cookie:
            found = accounts.session(cookie)
            if found is None:
                return None
            user, csrf = found
            if request.method not in _SAFE:
                sent = request.headers.get("x-csrf-token", "")
                from pgv.server.accounts import same
                if not sent or not same(sent, csrf):
                    raise HTTPException(403, "missing or wrong X-CSRF-Token")
            return user
        return None

    def user_required(request: Request, who: User | None = Depends(principal)) -> User:
        if who is None:
            raise HTTPException(401, "sign in, or send an API token", {"WWW-Authenticate": "Bearer"})
        return who

    def admin_required(request: Request, who: User = Depends(user_required)) -> User:
        if not who.is_admin:
            accounts.audit("admin", "denied", user=who, target=request.url.path, remote_addr=client(request))
            raise HTTPException(403, "server administrators only")
        return who

    def repo_role(who: User, repo: str, needed: str, request: Request):
        grant = accounts.grant_for(who, repo)
        if grant is None or not at_least(grant.role, needed):
            accounts.audit(f"repo.{needed}", "denied", user=who, target=repo, remote_addr=client(request))
            # the same answer whether the repository exists or not: names are not revealed
            raise HTTPException(404, f"no repository {repo!r} you can {needed}")
        return grant

    app.state.require_repo = repo_role
    app.state.user_required = user_required

    # -- session ---------------------------------------------------------------------------------
    @app.post(f"{API}/session")
    def login(body: Login, request: Request, response: Response):
        if accounts.recent_login_failures(body.username) >= LOGIN_FAILURE_LIMIT:
            accounts.audit("login", "denied", username=body.username, remote_addr=client(request))
            raise HTTPException(429, "too many failed sign-ins for this user; wait 15 minutes")
        user = accounts.check_password(body.username, body.password)
        if user is None:
            accounts.audit("login", "failed", username=body.username, remote_addr=client(request))
            raise HTTPException(401, "wrong username or password")
        secret, csrf = accounts.create_session(user, cfg.session_hours)
        response.set_cookie(SESSION_COOKIE, secret, max_age=cfg.session_hours * 3600, httponly=True,
                            samesite="lax", secure=cfg.tls, path="/")
        accounts.audit("login", "ok", user=user, remote_addr=client(request))
        return {"username": user.username, "is_admin": user.is_admin, "csrf_token": csrf}

    @app.delete(f"{API}/session")
    def logout(request: Request, response: Response, who: User = Depends(user_required)):
        cookie = request.cookies.get(SESSION_COOKIE)
        if cookie:
            accounts.end_session(cookie)
        response.delete_cookie(SESSION_COOKIE, path="/")
        accounts.audit("logout", "ok", user=who, remote_addr=client(request))
        return {"ok": True}

    @app.get(f"{API}/me")
    def me(who: User = Depends(user_required)):
        return {"username": who.username, "is_admin": who.is_admin,
                "repositories": [g.__dict__ for g in accounts.grants(who)]}

    # -- API tokens ------------------------------------------------------------------------------
    @app.post(f"{API}/tokens", status_code=201)
    def new_token(body: NewToken, request: Request, who: User = Depends(user_required)):
        tid, secret = accounts.create_token(who, body.name, body.expires_days)
        accounts.audit("token.create", "ok", user=who, target=f"token {tid}", remote_addr=client(request))
        return {"id": tid, "token": secret, "note": "shown once: store it now (pgv keeps only a hash)"}

    @app.get(f"{API}/tokens")
    def list_tokens(who: User = Depends(user_required)):
        return accounts.tokens(who)

    @app.delete(f"{API}/tokens/{{token_id}}")
    def revoke_token(token_id: int, request: Request, who: User = Depends(user_required)):
        accounts.revoke_token(who, token_id)
        accounts.audit("token.revoke", "ok", user=who, target=f"token {token_id}", remote_addr=client(request))
        return {"ok": True}

    # -- users (server administrators) -----------------------------------------------------------
    @app.post(f"{API}/users", status_code=201)
    def new_user(body: NewUser, request: Request, who: User = Depends(admin_required)):
        u = accounts.create_user(body.username, body.password, is_admin=body.is_admin)
        accounts.audit("user.create", "ok", user=who, target=u.username, remote_addr=client(request))
        return {"username": u.username, "is_admin": u.is_admin}

    @app.get(f"{API}/users")
    def list_users(who: User = Depends(admin_required)):
        return [{"username": u.username, "is_admin": u.is_admin, "disabled": d} for u, d in accounts.users()]

    @app.patch(f"{API}/users/{{username}}")
    def change_user(username: str, body: UserChange, request: Request, who: User = Depends(admin_required)):
        if username == who.username and (body.disabled or body.is_admin is False):
            raise HTTPException(400, "you cannot disable or demote yourself")
        accounts.update_user(username, disabled=body.disabled, password=body.password, is_admin=body.is_admin)
        accounts.audit("user.change", "ok", user=who, target=username, remote_addr=client(request))
        return {"ok": True}

    # -- repositories and permissions ------------------------------------------------------------
    @app.post(f"{API}/repos", status_code=201)
    def new_repo(body: NewRepo, request: Request, who: User = Depends(admin_required)):
        info = meta.create_repository(body.name, cfg.store, body.schema_name)
        accounts.audit("repo.create", "ok", user=who, target=info.name, remote_addr=client(request))
        return {"name": info.name, "schema": info.schema_name}

    @app.get(f"{API}/repos")
    def list_repos(who: User = Depends(user_required)):
        return [{"name": g.repository, "role": g.role, "view_data": g.view_data} for g in accounts.grants(who)]

    @app.get(f"{API}/repos/{{repo}}/permissions")
    def repo_permissions(repo: str, request: Request, who: User = Depends(user_required)):
        repo_role(who, repo, "admin", request)
        return accounts.permissions_of(repo)

    @app.put(f"{API}/repos/{{repo}}/permissions/{{username}}")
    def set_permission(repo: str, username: str, body: Permission, request: Request,
                       who: User = Depends(user_required)):
        repo_role(who, repo, "admin", request)
        accounts.grant(username, repo, body.role, body.view_data)
        accounts.audit("permission.set", "ok", user=who, target=f"{repo}:{username}:{body.role}"
                       f"{'+data' if body.view_data else ''}", remote_addr=client(request))
        return {"ok": True}

    @app.delete(f"{API}/repos/{{repo}}/permissions/{{username}}")
    def drop_permission(repo: str, username: str, request: Request, who: User = Depends(user_required)):
        repo_role(who, repo, "admin", request)
        accounts.revoke(username, repo)
        accounts.audit("permission.remove", "ok", user=who, target=f"{repo}:{username}", remote_addr=client(request))
        return {"ok": True}

    @app.get(f"{API}/audit")
    def audit_log(limit: int = 200, who: User = Depends(admin_required)):
        return accounts.audit_entries(min(max(limit, 1), 1000))

    from pgv.server import browse, merge_requests, transfer
    app.include_router(transfer.router(app))
    app.include_router(browse.router(app))
    app.include_router(merge_requests.router(app))
    _serve_web(app, cfg)
    return app


def _serve_web(app: FastAPI, cfg: ServerConfig) -> None:
    """The React app (decision 63): its files, and index.html for every other non-API path (the app
    routes in the browser)."""
    from pathlib import Path

    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles
    web = Path(cfg.web_dir) if cfg.web_dir else Path(__file__).resolve().parents[2] / "web" / "dist"
    index = web / "index.html"
    if not index.is_file():
        return                                    # API only (the UI is not built)
    app.mount("/assets", StaticFiles(directory=web / "assets"), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str):
        if path.startswith("api/"):
            raise HTTPException(404, "no such API endpoint")
        return FileResponse(index)


def serve(cfg: ServerConfig) -> None:                          # pragma: no cover - exercised by hand
    import uvicorn
    cfg.check()
    uvicorn.run(create_app(cfg), host=cfg.host, port=cfg.port, ssl_certfile=cfg.tls_cert, ssl_keyfile=cfg.tls_key,
                log_level="info", access_log=False)            # no access log: URLs may carry repository names only
