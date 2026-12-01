"""A team server with users, a repository and a developer's local repository, for Phase 5 tests.

The real FastAPI app runs in-process; pgv's HTTPS remote talks to it through the test client."""
from __future__ import annotations

from dataclasses import dataclass, field

from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from pgv.core import remote as rm
from pgv.core.metadata import MetadataStore
from pgv.core.repository import Repository
from pgv.core.worktrees import Workspace
from pgv.server.app import create_app
from pgv.server.config import ServerConfig
from pgv.storage import http as pgv_http
from pgv.storage.encrypted import new_master_key
from pgv.storage.local import LocalObjectStore
from tests.conftest import ADMIN_DSN
from tests.integration.test_snapshot_restore import run

PW = "a long enough password"


def no_password(dsn: str) -> str:
    d = conninfo_to_dict(dsn)
    d.pop("password", None)
    return make_conninfo(**d)


@dataclass
class World:
    app: object
    client: TestClient
    tokens: dict[str, str] = field(default_factory=dict)
    monkeypatch: object = None

    def headers(self, user: str) -> dict:
        return {"Authorization": f"Bearer {self.tokens[user]}"}

    def as_user(self, user: str) -> None:
        self.monkeypatch.setenv("PGV_TOKEN", self.tokens[user])

    def get(self, user: str, path: str, **kw):
        return self.client.get(path, headers=self.headers(user), **kw)

    def post(self, user: str, path: str, **kw):
        return self.client.post(path, headers=self.headers(user), **kw)


def make_server(create_database, tmp_path, monkeypatch, *, users=(), repos=("shop",), scratch: bool = False) -> World:
    """users: (name, {repo: (role, view_data)}); "root" is always a server admin."""
    monkeypatch.setenv("PGPASSWORD", conninfo_to_dict(ADMIN_DSN).get("password") or "")
    key = tmp_path / "server.key"
    key.write_text(new_master_key())
    monkeypatch.setenv("PGV_SERVER_ENCRYPTION_KEY_FILE", str(key))
    cfg = ServerConfig(no_password(create_database("pgv_hub_meta")), str(tmp_path / "hub"),
                       scratch_dsn=no_password(ADMIN_DSN) if scratch else None)
    app = create_app(cfg)
    client = TestClient(app)
    monkeypatch.setattr(pgv_http, "CLIENT_FACTORY", lambda url: client)
    acc = app.state.pgv.accounts
    w = World(app, client, monkeypatch=monkeypatch)
    root = acc.create_user("root", PW, is_admin=True)
    w.tokens["root"] = acc.create_token(root, "t")[1]
    for r in repos:
        app.state.pgv.meta.create_repository(r, str(tmp_path / "hub"), "public")
    for name, grants in users:
        u = acc.create_user(name, PW)
        for repo, (role, data) in grants.items():
            acc.grant(name, repo, role, data)
        w.tokens[name] = acc.create_token(u, "t")[1]
    return w


def developer(create_database, tmp_path, name: str, schema_sql: str, url: str):
    """A developer's repository (its source database is main's working database), with `origin` = url."""
    source = create_database(f"pgv_{name}")
    run(source, schema_sql)
    repo = Repository.init(MetadataStore(create_database(f"pgv_{name}_meta")), LocalObjectStore(tmp_path / name),
                           name, source)[0]
    ws = Workspace(repo, ADMIN_DSN)
    ws.commit("main", "base", name)
    rm.add_remote(repo, "origin", url, None)
    return repo, ws, source
