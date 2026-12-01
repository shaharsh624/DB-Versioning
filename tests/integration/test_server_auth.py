"""The team server's foundation (Phase 5a, decisions 59-61): sign-in, tokens, CSRF, permissions,
audit, at-rest encryption key, configuration safety.  Against a real metadata database."""
from __future__ import annotations

import dataclasses

import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from pgv.core.metadata import MetadataStore
from pgv.errors import RepositoryError
from pgv.postgres.connection import connect
from pgv.server.accounts import Accounts
from pgv.server.app import SESSION_COOKIE, create_app
from pgv.server.config import ServerConfig
from pgv.storage.encrypted import new_master_key
from tests.conftest import ADMIN_DSN

ADMIN_PW = "correct horse battery staple"
USER_PW = "another long password 42"


def no_password(dsn: str) -> str:
    d = conninfo_to_dict(dsn)
    d.pop("password", None)
    return make_conninfo(**d)


@pytest.fixture
def cfg(create_database, tmp_path, monkeypatch):
    monkeypatch.setenv("PGPASSWORD", conninfo_to_dict(ADMIN_DSN).get("password") or "")
    key = tmp_path / "server.key"
    key.write_text(new_master_key())
    monkeypatch.setenv("PGV_SERVER_ENCRYPTION_KEY_FILE", str(key))
    return ServerConfig(no_password(create_database("pgv_srv_meta")), str(tmp_path / "store"))


@pytest.fixture
def server(cfg):
    app = create_app(cfg)
    accounts: Accounts = app.state.pgv.accounts
    accounts.create_user("root", ADMIN_PW, is_admin=True)
    return TestClient(app), accounts, cfg


def login(client, username, password):
    r = client.post("/api/v1/session", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["csrf_token"]


def token_for(client, username, password) -> str:
    csrf = login(client, username, password)
    t = client.post("/api/v1/tokens", json={"name": "t"}, headers={"X-CSRF-Token": csrf}).json()["token"]
    client.cookies.clear()
    return t


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_sign_in_sessions_and_csrf(server):
    client, accounts, _ = server
    assert client.get("/api/v1/me").status_code == 401
    bad_user = client.post("/api/v1/session", json={"username": "nobody", "password": ADMIN_PW})
    bad_pw = client.post("/api/v1/session", json={"username": "root", "password": "wrong password!!"})
    assert bad_user.status_code == bad_pw.status_code == 401 and bad_user.json() == bad_pw.json()  # no hint
    r = client.post("/api/v1/session", json={"username": "root", "password": ADMIN_PW})
    csrf = r.json()["csrf_token"]
    cookie = [h for h in r.headers.get_list("set-cookie") if h.startswith(SESSION_COOKIE)][0]
    assert "HttpOnly" in cookie and "samesite=lax" in cookie.lower()
    assert client.get("/api/v1/me").json()["username"] == "root"
    assert client.post("/api/v1/tokens", json={"name": "x"}).status_code == 403              # no CSRF token
    assert client.post("/api/v1/tokens", json={"name": "x"}, headers={"X-CSRF-Token": "forged"}).status_code == 403
    assert client.post("/api/v1/tokens", json={"name": "x"}, headers={"X-CSRF-Token": csrf}).status_code == 201
    assert client.delete("/api/v1/session", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.get("/api/v1/me").status_code == 401
    outcomes = [(e["action"], e["outcome"]) for e in accounts.audit_entries()]
    assert ("login", "failed") in outcomes and ("login", "ok") in outcomes and ("logout", "ok") in outcomes


def test_tokens_expire_and_are_revocable(server):
    client, accounts, _ = server
    token = token_for(client, "root", ADMIN_PW)
    assert client.get("/api/v1/me", headers=bearer(token)).status_code == 200
    tid = client.get("/api/v1/tokens", headers=bearer(token)).json()[0]["id"]
    with connect(accounts.meta._dsn) as c:
        c.execute("UPDATE pgv_meta.tokens SET expires_at = now() - interval '1 second' WHERE id = %s", (tid,))
        c.commit()
    assert client.get("/api/v1/me", headers=bearer(token)).status_code == 401
    other = token_for(client, "root", ADMIN_PW)
    oid = [t["id"] for t in client.get("/api/v1/tokens", headers=bearer(other)).json() if not t["revoked"]][-1]
    assert client.delete(f"/api/v1/tokens/{oid}", headers=bearer(other)).status_code == 200
    assert client.get("/api/v1/me", headers=bearer(other)).status_code == 401


def test_permissions_on_repositories(server):
    client, accounts, _ = server
    root = bearer(token_for(client, "root", ADMIN_PW))
    assert client.post("/api/v1/users", json={"username": "ann", "password": USER_PW}, headers=root).status_code == 201
    assert client.post("/api/v1/repos", json={"name": "shop"}, headers=root).status_code == 201
    ann = bearer(token_for(client, "ann", USER_PW))
    assert client.post("/api/v1/users", json={"username": "x", "password": USER_PW}, headers=ann).status_code == 403
    assert client.get("/api/v1/repos", headers=ann).json() == []
    assert client.get("/api/v1/repos/shop/permissions", headers=ann).status_code == 404     # does not reveal it
    assert client.get("/api/v1/repos/nope/permissions", headers=ann).status_code == 404
    client.put("/api/v1/repos/shop/permissions/ann", json={"role": "read"}, headers=root)
    assert client.get("/api/v1/repos", headers=ann).json() == [{"name": "shop", "role": "read", "view_data": False}]
    assert client.put("/api/v1/repos/shop/permissions/ann", json={"role": "admin"}, headers=ann).status_code == 404
    client.put("/api/v1/repos/shop/permissions/ann", json={"role": "admin", "view_data": True}, headers=root)
    assert client.get("/api/v1/repos/shop/permissions", headers=ann).status_code == 200      # repo admin now
    denied = [e for e in accounts.audit_entries() if e["outcome"] == "denied"]
    assert any(e["username"] == "ann" and e["action"] == "admin" for e in denied)


def test_repeated_wrong_passwords_lock_the_account_for_a_while(server):
    client, _, _ = server
    for _ in range(10):
        client.post("/api/v1/session", json={"username": "root", "password": "not the password"})
    r = client.post("/api/v1/session", json={"username": "root", "password": ADMIN_PW})
    assert r.status_code == 429                                         # even the right password, for now


def test_disabling_a_user_ends_their_sessions_and_tokens(server):
    client, accounts, _ = server
    root = bearer(token_for(client, "root", ADMIN_PW))
    client.post("/api/v1/users", json={"username": "bob", "password": USER_PW}, headers=root)
    bob = bearer(token_for(client, "bob", USER_PW))
    login(client, "bob", USER_PW)
    assert client.patch("/api/v1/users/bob", json={"disabled": True}, headers=root).status_code == 200
    assert client.get("/api/v1/me", headers=bob).status_code == 401
    assert client.get("/api/v1/me").status_code == 401                  # the browser session too
    assert client.patch("/api/v1/users/root", json={"disabled": True}, headers=root).status_code == 400


def test_no_secret_is_ever_stored(server):
    client, accounts, _ = server
    token = token_for(client, "root", ADMIN_PW)
    client.post("/api/v1/session", json={"username": "root", "password": "a wrong guess 123"})
    secrets_ = [ADMIN_PW, token, token[5:], "a wrong guess 123"]
    with connect(accounts.meta._dsn) as c:
        dump = " ".join(r[0] for t in ("users", "tokens", "sessions", "audit", "server_settings")
                        for r in c.execute(f"SELECT row_to_json(x)::text FROM pgv_meta.{t} x"))
    assert not any(s in dump for s in secrets_)


def test_configuration_safety(cfg, monkeypatch, tmp_path):
    with pytest.raises(RepositoryError, match="plain HTTP"):
        dataclasses.replace(cfg, host="0.0.0.0").check()
    dataclasses.replace(cfg, host="0.0.0.0", tls_cert="c.pem", tls_key="k.pem").check()          # TLS: fine
    with pytest.raises(RepositoryError, match="password"):
        dataclasses.replace(cfg, metadata_dsn=ADMIN_DSN).check()
    create_app(cfg)                                                      # records the key's check value
    other = tmp_path / "other.key"
    other.write_text(new_master_key())
    monkeypatch.setenv("PGV_SERVER_ENCRYPTION_KEY_FILE", str(other))
    with pytest.raises(RepositoryError, match="encryption key does not match"):
        create_app(cfg)


def test_the_server_store_is_encrypted_at_rest(server):
    client, accounts, cfg = server
    from pgv.storage.object_store import ObjectKind
    store = client.app.state.pgv.store
    h = store.put(ObjectKind.SCHEMA, b"a secret schema text").hash
    import pathlib
    import zlib
    objects = pathlib.Path(cfg.store) / "objects"
    raw = [p.read_bytes() for p in objects.rglob("*") if p.is_file()]

    def readable(data: bytes) -> bool:                 # a plain object is zlib-compressed text
        try:
            return b"secret schema" in zlib.decompress(data)
        except zlib.error:
            return False
    assert raw and not any(readable(r) for r in raw)                      # encrypted, not just compressed
    assert not (objects / h[:2] / h[2:]).exists()                          # nor stored under its own name
    assert store.get(h, ObjectKind.SCHEMA) == b"a secret schema text"
